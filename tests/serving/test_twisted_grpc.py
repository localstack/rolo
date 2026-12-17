"""Tests for native gRPC serving through twisted, with grpcio as client, and the h2 library where the tests need to
see the HTTP/2 frames."""

import collections
import contextlib
import inspect
import json
import socket
import threading
import time
import typing as t

import grpc
import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings
import pytest
import twisted
from twisted.internet.address import IPv4Address
from twisted.python.threadpool import ThreadPool
from twisted.web import _http2
from twisted.web import http as twisted_http
from twisted.web._http2 import H2Connection
from werkzeug.exceptions import Forbidden, MethodNotAllowed

from rolo import Request, Response, Router, route
from rolo.gateway import Gateway, HandlerChain, RequestContext
from rolo.gateway.handlers import RouterHandler
from rolo.grpc import CallCancelledError, GrpcError, GrpcRequest, StatusCode
from rolo.grpc.protocol import encode_message
from rolo.routing import handler_dispatcher
from rolo.serving.twisted import PriorKnowledgeHTTPChannelProtocol, TwistedGateway
from rolo.serving.twisted_grpc import (
    DEFAULT_CONNECTION_WINDOW_SIZE,
    DEFAULT_STREAM_WINDOW_SIZE,
    RESET_LIMITS_SUPPORTED,
    GrpcH2Connection,
    GrpcStream,
    TrailersH2Connection,
    _runDoneCallback,
)
from rolo.serving.twisted_h2 import BdpEstimator, RoloH2Connection

GRPCIO_TIMEOUT_ROUNDING = 1.02
"""How much longer than its timeout the deadline may be that grpcio sends in the grpc-timeout header, at most: it rounds
the timeout up, like to 501m for 0.5 seconds, and 5010m for 5 seconds."""

LARGE = 2 * 1024 * 1024
"""Larger than the flow-control windows of a stream (HTTP/2's default 64 KiB, and the 1 MiB the window of a gRPC call
grows to at most by default), and the 16 KiB frame size."""

requires_reset_limits = pytest.mark.skipif(
    not RESET_LIMITS_SUPPORTED, reason="twisted limits stream resets from 26.10 on"
)


@pytest.fixture
def router() -> Router:
    return Router(handler_dispatcher())


@pytest.fixture
def gateway(router) -> Gateway:
    return Gateway(request_handlers=[RouterHandler(router)])


@pytest.fixture(params=["h2c", "tls"])
def serve_grpc(request, serve_twisted_tcp_server, serve_twisted_tls_server, self_signed_cert):
    """Serves a gateway with gRPC enabled, and returns a grpcio channel to it. Parametrized for cleartext HTTP/2
    (prior knowledge) and TLS with ALPN."""
    channels = []

    def _serve(gateway: Gateway, options: list[tuple] = None) -> grpc.Channel:
        options = list(options or [])
        site = TwistedGateway(gateway, grpc=True)
        if request.param == "tls":
            server = serve_twisted_tls_server(site)
            credentials = grpc.ssl_channel_credentials(root_certificates=self_signed_cert[0])
            options.append(("grpc.ssl_target_name_override", "localhost"))
            channel = grpc.secure_channel(f"127.0.0.1:{server.port}", credentials, options)
        else:
            server = serve_twisted_tcp_server(site)
            channel = grpc.insecure_channel(f"127.0.0.1:{server.port}", options)
        channels.append(channel)
        return channel

    yield _serve

    for _channel in channels:
        _channel.close()


@pytest.fixture
def serve_grpc_h2c(serve_twisted_tcp_server):
    """Serves a gateway with gRPC enabled over cleartext HTTP/2, and returns a grpcio channel to it."""
    channels = []

    def _serve(gateway: Gateway, options: list[tuple] = None, grpc_enabled: bool = True):
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=grpc_enabled))
        channel = grpc.insecure_channel(f"127.0.0.1:{server.port}", list(options or []))
        channels.append(channel)
        return channel, server

    yield _serve

    for _channel in channels:
        _channel.close()


RawResponse = collections.namedtuple(
    "RawResponse", ["headers", "data", "trailers", "reset", "events"]
)


class RawH2Client:
    """
    A minimal HTTP/2 client on top of h2, for tests that need to see or control the frames. It acknowledges the data
    it receives like h2 does, once half of a window arrived, unless ``acknowledge`` is turned off, or set to
    ``"each"``: every DATA frame right away, like a client with large windows that keeps up.
    """

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.conn = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=True, header_encoding=None)
        )
        self.conn.initiate_connection()
        self.events: dict[int, list] = collections.defaultdict(list)
        self.acknowledge = True
        self._flush()

    def close(self):
        self.sock.close()

    def _flush(self):
        data = self.conn.data_to_send()
        if data:
            self.sock.sendall(data)

    def start(
        self,
        path: bytes,
        headers: list[tuple[bytes, bytes]] = None,
        method: bytes = b"POST",
        content_type: bytes | None = b"application/grpc",
        end_stream: bool = False,
    ) -> int:
        stream_id = self.conn.get_next_available_stream_id()
        request_headers = [
            (b":method", method),
            (b":scheme", b"http"),
            (b":path", path),
            (b":authority", b"localhost"),
        ]
        if content_type:
            request_headers.append((b"content-type", content_type))
            request_headers.append((b"te", b"trailers"))
        request_headers.extend(headers or [])
        self.conn.send_headers(stream_id, request_headers, end_stream=end_stream)
        self._flush()
        return stream_id

    def send(self, stream_id: int, data: bytes, end_stream: bool = False, timeout: float = 5):
        """Sends data as the flow-control windows allow, reading from the server while they are exhausted."""
        view = memoryview(data)
        while len(view):
            window = min(
                self.conn.local_flow_control_window(stream_id), self.conn.max_outbound_frame_size
            )
            if window <= 0:
                self.read(timeout)
                continue
            chunk, view = view[:window], view[window:]
            self.conn.send_data(stream_id, bytes(chunk), end_stream=end_stream and not len(view))
            self._flush()
        if end_stream and not data:
            self.conn.end_stream(stream_id)
            self._flush()

    def read(self, timeout: float = 5):
        self.sock.settimeout(timeout)
        data = self.sock.recv(65535)
        if not data:
            raise ConnectionError("server closed the connection")
        for event in self.conn.receive_data(data):
            self.events[getattr(event, "stream_id", 0) or 0].append(event)
            if isinstance(event, h2.events.DataReceived) and self.acknowledge == "each":
                if event.flow_controlled_length:
                    self.conn.increment_flow_control_window(event.flow_controlled_length)
                    with contextlib.suppress(h2.exceptions.StreamClosedError):
                        self.conn.increment_flow_control_window(
                            event.flow_controlled_length, event.stream_id
                        )
            elif isinstance(event, h2.events.DataReceived) and self.acknowledge:
                self.conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
        self._flush()

    def response(self, stream_id: int, timeout: float = 5) -> RawResponse:
        """Waits until the stream ended or was reset."""
        end = time.monotonic() + timeout
        while not any(
            isinstance(e, (h2.events.StreamEnded, h2.events.StreamReset))
            for e in self.events[stream_id]
        ):
            self.read(max(0.01, end - time.monotonic()))
        # a reset may follow the end of the stream right away
        self._read_pending()
        headers, data, trailers, reset = None, b"", None, None
        for event in self.events[stream_id]:
            if isinstance(event, h2.events.ResponseReceived):
                headers = list(event.headers)
            elif isinstance(event, h2.events.DataReceived):
                data += event.data
            elif isinstance(event, h2.events.TrailersReceived):
                trailers = list(event.headers)
            elif isinstance(event, h2.events.StreamReset):
                reset = event.error_code
        return RawResponse(headers, data, trailers, reset, self.events[stream_id])

    def _read_pending(self):
        try:
            self.read(0.1)
        except TimeoutError:
            pass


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
    assert event.wait(timeout), "timed out waiting for the server"


def _wait_for_windows(
    client: RawH2Client, connection_window_opened: bool = True, timeout: float = 5
):
    """Reads until the server's SETTINGS frame arrived, and the WINDOW_UPDATE frame that opens the connection's
    window, if ``connection_window_opened``."""

    def received(event_type) -> bool:
        return any(isinstance(e, event_type) for e in client.events[0])

    end = time.monotonic() + timeout
    while not received(h2.events.RemoteSettingsChanged) or (
        connection_window_opened and not received(h2.events.WindowUpdated)
    ):
        client.read(max(0.01, end - time.monotonic()))


def _read_until(client: RawH2Client, condition: t.Callable[[], bool], timeout: float = 5):
    end = time.monotonic() + timeout
    while not condition():
        client.read(max(0.01, end - time.monotonic()))


def _window_updates(client: RawH2Client, stream_id: int) -> list[int]:
    """The increments of the WINDOW_UPDATE frames the client received for the stream, 0 for the connection."""
    return [e.delta for e in client.events[stream_id] if isinstance(e, h2.events.WindowUpdated)]


class ConnectionsGateway(TwistedGateway):
    """A ``TwistedGateway`` that serves gRPC, and keeps the HTTP/2 connections it builds for tests that look into
    them."""

    def __init__(self, gateway: Gateway, grpc: bool = True):
        super().__init__(gateway, grpc=grpc)
        self.connections: list[GrpcH2Connection] = []

    def buildH2Connection(self) -> GrpcH2Connection:
        connection = super().buildH2Connection()
        self.connections.append(connection)
        return connection


def _round_trip(client: RawH2Client):
    """Waits for the ACK of a PING, once the server handled everything the client sent before."""
    acks = sum(isinstance(e, h2.events.PingAckReceived) for e in client.events[0])
    client.conn.ping(b"rolotest")
    client._flush()
    end = time.monotonic() + 5
    while sum(isinstance(e, h2.events.PingAckReceived) for e in client.events[0]) == acks:
        client.read(max(0.01, end - time.monotonic()))


def set_estimate(estimator: BdpEstimator, bdp: int):
    """Sets a connection's estimate of the bandwidth-delay product, which the windows of its streams may grow to,
    and keeps it there."""
    estimator.bdp = estimator.limit = bdp


class TestStreamingModes:
    def test_unary(self, serve_grpc, router, gateway):
        @route("/test.Echo/Unary", methods=["GRPC"])
        def unary(request: GrpcRequest):
            message = request.call.receive()
            assert request.call.receive() is None
            request.call.send(message[::-1])
            request.call.finish(trailing_metadata=[("x-trailer", "value")])

        router.add(unary)
        channel = serve_grpc(gateway)

        response, call = channel.unary_unary("/test.Echo/Unary").with_call(b"hello", timeout=5)

        assert response == b"olleh"
        assert call.code() == grpc.StatusCode.OK
        assert ("x-trailer", "value") in [(m.key, m.value) for m in call.trailing_metadata()]

    def test_server_streaming(self, serve_grpc, router, gateway):
        @route("/test.Echo/ServerStreaming", methods=["GRPC"])
        def server_streaming(request: GrpcRequest):
            count = int(request.call.receive())
            for i in range(count):
                request.call.send(str(i).encode())
            request.call.finish()

        router.add(server_streaming)
        channel = serve_grpc(gateway)

        responses = list(channel.unary_stream("/test.Echo/ServerStreaming")(b"5", timeout=5))

        assert responses == [b"0", b"1", b"2", b"3", b"4"]

    def test_client_streaming(self, serve_grpc, router, gateway):
        @route("/test.Echo/ClientStreaming", methods=["GRPC"])
        def client_streaming(request: GrpcRequest):
            messages = list(request.call)
            request.call.send(b",".join(messages))
            request.call.finish()

        router.add(client_streaming)
        channel = serve_grpc(gateway)

        response = channel.stream_unary("/test.Echo/ClientStreaming")(
            iter([b"a", b"b", b"c"]), timeout=5
        )

        assert response == b"a,b,c"

    def test_bidi_streaming_is_not_buffered(self, serve_grpc, router, gateway):
        """Each response is sent before the client sends the next message, which deadlocks if the server waits
        for the end of the request."""

        @route("/test.Echo/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            for message in request.call:
                request.call.send(message.upper())

        router.add(bidi)
        channel = serve_grpc(gateway)

        responses = []
        received = threading.Event()

        def requests():
            for message in [b"one", b"two", b"three"]:
                received.clear()
                yield message
                _wait(received)

        for response in channel.stream_stream("/test.Echo/Bidi")(requests(), timeout=5):
            responses.append(response)
            received.set()

        assert responses == [b"ONE", b"TWO", b"THREE"]

    @pytest.mark.parametrize("compression", [grpc.Compression.NoCompression, grpc.Compression.Gzip])
    def test_large_messages(self, serve_grpc, router, gateway, compression):
        """Messages larger than the flow-control window are split over many frames and window updates, in both
        directions."""

        @route("/test.Echo/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            for message in request.call:
                request.call.send(message)

        router.add(bidi)
        channel = serve_grpc(gateway)
        messages = [bytes([i]) * (LARGE + i) for i in range(3)]

        responses = list(
            channel.stream_stream("/test.Echo/Bidi")(
                iter(messages), timeout=20, compression=compression
            )
        )

        assert responses == messages

    def test_server_compression(self, serve_grpc, router, gateway):
        @route("/test.Echo/Compressed", methods=["GRPC"])
        def compressed(request: GrpcRequest):
            request.call.set_compression("gzip")
            request.call.send(request.call.receive() * 1000)
            request.call.send(b"uncompressed", compress_message=False)
            request.call.finish()

        router.add(compressed)
        channel = serve_grpc(gateway)

        responses = list(channel.unary_stream("/test.Echo/Compressed")(b"abc", timeout=5))

        assert responses == [b"abc" * 1000, b"uncompressed"]


class TestCancellation:
    def test_client_cancels_server_streaming(self, serve_grpc, router, gateway):
        outcome = {}
        done = threading.Event()
        callback_called = threading.Event()

        @route("/test.Cancel/ServerStreaming", methods=["GRPC"])
        def server_streaming(request: GrpcRequest):
            request.call.add_done_callback(lambda call: callback_called.set())
            try:
                # keeps sending until the flow-control window is exhausted, then blocks
                for _ in range(100_000):
                    request.call.send(b"x" * 1024)
            except CallCancelledError as e:
                outcome["error"] = e
                outcome["cancelled"] = request.call.cancelled
            finally:
                done.set()

        router.add(server_streaming)
        channel = serve_grpc(gateway)

        call = channel.unary_stream("/test.Cancel/ServerStreaming")(b"", timeout=10)
        for _ in range(3):
            next(call)
        call.cancel()

        _wait(done)
        _wait(callback_called)
        assert outcome["cancelled"] is True
        assert outcome["error"].code == StatusCode.CANCELLED
        assert outcome["error"].reset_code == 0x8

    def test_client_cancels_while_handler_receives(self, serve_grpc, router, gateway):
        outcome = {}
        done = threading.Event()

        @route("/test.Cancel/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            try:
                while True:
                    request.call.send(request.call.receive(timeout=10))
            except CallCancelledError as e:
                outcome["error"] = e
            finally:
                done.set()

        router.add(bidi)
        channel = serve_grpc(gateway)
        unblock = threading.Event()

        def requests():
            yield b"first"
            unblock.wait(5)

        call = channel.stream_stream("/test.Cancel/Bidi")(requests(), timeout=10)
        assert next(call) == b"first"
        call.cancel()
        unblock.set()

        _wait(done)
        assert outcome["error"].code == StatusCode.CANCELLED

    def test_deadline_exceeded(self, serve_grpc, router, gateway):
        outcome = {}
        done = threading.Event()

        @route("/test.Deadline/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            outcome["time_remaining"] = request.call.time_remaining()
            try:
                request.call.receive(timeout=10)
            except CallCancelledError as e:
                outcome["error"] = e
            finally:
                done.set()

        router.add(bidi)
        channel = serve_grpc(gateway)
        unblock = threading.Event()

        def requests():
            unblock.wait(5)
            yield from ()

        with pytest.raises(grpc.RpcError) as e:
            list(channel.stream_stream("/test.Deadline/Bidi")(requests(), timeout=0.5))
        unblock.set()

        assert e.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
        _wait(done)
        # grpcio rounds the timeout up when it encodes the grpc-timeout header, like 501m for 0.5 seconds, so the server
        # may get a bit more than the client's timeout
        assert 0 < outcome["time_remaining"] <= 0.5 * GRPCIO_TIMEOUT_ROUNDING
        # the client resets the stream on its own deadline, which may arrive before the server's timer fires
        assert outcome["error"].code in (StatusCode.DEADLINE_EXCEEDED, StatusCode.CANCELLED)

    def test_server_enforces_deadline(self, serve_twisted_tcp_server, raw_client, router, gateway):
        """A client that doesn't enforce the deadline itself gets DEADLINE_EXCEEDED from the server."""
        outcome = {}
        done = threading.Event()

        @route("/test.Deadline/Wait", methods=["GRPC"])
        def wait(request: GrpcRequest):
            try:
                request.call.receive(timeout=10)
            except CallCancelledError as e:
                outcome["error"] = e
            finally:
                done.set()

        router.add(wait)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Deadline/Wait", [(b"grpc-timeout", b"200m")])
        response = client.response(stream_id)

        assert response.headers[0] == (b":status", b"200")
        assert (b"grpc-status", b"4") in response.headers
        assert response.trailers is None, "expected a trailers-only response"
        _wait(done)
        assert outcome["error"].code == StatusCode.DEADLINE_EXCEEDED

    def test_deadline_not_enforced(self, serve_twisted_tcp_server, raw_client, router, gateway):
        @route("/test.Deadline/Proxy", methods=["GRPC"])
        def proxy(request: GrpcRequest):
            request.grpc_stream.enforce_deadline = False
            time.sleep(0.5)
            request.call.finish(StatusCode.OK)

        router.add(proxy)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Deadline/Proxy", [(b"grpc-timeout", b"100m")])
        response = client.response(stream_id)

        assert (b"grpc-status", b"0") in response.headers

    def test_handler_finishes_before_request_ended(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """The server resets the stream with NO_ERROR after the status, and ignores data the client still sends."""

        @route("/test.Early/Finish", methods=["GRPC"])
        def finish(request: GrpcRequest):
            request.call.finish(StatusCode.INVALID_ARGUMENT, "too early")

        @route("/test.Early/Echo", methods=["GRPC"])
        def echo(request: GrpcRequest):
            request.call.send(request.call.receive())
            request.call.finish()

        router.add([finish, echo])
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Early/Finish")
        response = client.response(stream_id)
        assert (b"grpc-status", b"3") in response.headers
        assert (b"grpc-message", b"too early") in response.headers
        assert response.reset == 0  # NO_ERROR

        # the connection still works
        stream_id = client.start(b"/test.Early/Echo")
        client.send(stream_id, encode_message(b"ping"), end_stream=True)
        response = client.response(stream_id)
        assert response.data == encode_message(b"ping")
        assert response.trailers == [(b"grpc-status", b"0")]


class TestFlowControl:
    def test_slow_handler_does_not_block_other_streams(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """
        A handler that doesn't read keeps the client from sending more on its stream, but not on the other streams
        of the connection: the connection's flow-control window is opened as data arrives, the stream's only once
        the handler consumed it.
        """
        release = threading.Event()
        received = []

        @route("/test.Slow/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            release.wait(10)
            received.extend(request.call)
            request.call.finish()

        @route("/echo", methods=["POST"])
        def echo(request: Request):
            return {"length": len(request.get_data())}

        router.add([upload, echo])
        site = TwistedGateway(gateway, grpc=True)
        # windows of the same size: filling the stream's window exhausts the connection's window too
        site.streamWindowSize = 65535
        site.connectionWindowSize = 65535
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)

        grpc_stream = client.start(b"/test.Slow/Upload")
        message = encode_message(b"x" * (3 * 65535))
        # fill the stream's window, which also exhausts the connection's window
        window = client.conn.local_flow_control_window(grpc_stream)
        client.send(grpc_stream, message[:window])

        # a request on another stream of the same connection still gets through
        http_stream = client.start(b"/echo", method=b"POST", content_type=b"text/plain")
        client.send(http_stream, b"y" * 100_000, end_stream=True)
        response = client.response(http_stream)
        assert json.loads(response.data) == {"length": 100_000}

        # the handler hasn't read, so the gRPC stream's window is still closed
        assert client.conn.local_flow_control_window(grpc_stream) == 0

        release.set()
        client.send(grpc_stream, message[window:], end_stream=True, timeout=10)
        response = client.response(grpc_stream, timeout=10)
        assert (b"grpc-status", b"0") in response.headers
        assert received == [b"x" * (3 * 65535)]

    @pytest.mark.parametrize(
        "stream_window, connection_window",
        [(None, None), (256 * 1024, 2 * 1024 * 1024), (65535, 65535)],
        ids=["defaults", "configured", "http2-defaults"],
    )
    def test_receive_windows(
        self, serve_twisted_tcp_server, raw_client, gateway, stream_window, connection_window
    ):
        """Every stream starts with HTTP/2's default window, whatever the windows of gRPC calls may grow to: the
        server advertises no other in its SETTINGS frame, so the requests that aren't gRPC calls get twisted's
        windows. It opens the connection's window with a WINDOW_UPDATE frame right after, since SETTINGS can't
        change it."""
        site = TwistedGateway(gateway, grpc=True)
        site.streamWindowSize = stream_window
        site.connectionWindowSize = connection_window
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)
        expected_connection_window = connection_window or DEFAULT_CONNECTION_WINDOW_SIZE

        _wait_for_windows(client, connection_window_opened=expected_connection_window > 65535)
        client._read_pending()

        settings = [e for e in client.events[0] if isinstance(e, h2.events.RemoteSettingsChanged)]
        initial_windows = [
            e.changed_settings[h2.settings.SettingCodes.INITIAL_WINDOW_SIZE].new_value
            for e in settings
            if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in e.changed_settings
        ]
        assert set(initial_windows) <= {65535}
        assert client.conn.remote_settings.initial_window_size == 65535
        assert client.conn.outbound_flow_control_window == expected_connection_window
        stream_id = client.start(b"/test.Window/Any")
        assert client.conn.local_flow_control_window(stream_id) == 65535

    def test_handler_that_doesnt_read_holds_no_more_than_the_default_window(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """A call's window doesn't grow while its handler doesn't read, even with the connection's estimate of the
        bandwidth-delay product at the limit, so the server holds no more than 65,535 bytes of the call. The padding
        of DATA frames, which the server acknowledges without the handler, doesn't grow it either. h2 would end the
        connection with a FLOW_CONTROL_ERROR if its view of the window were smaller than the client's."""
        release = threading.Event()
        received = []

        @route("/test.Window/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            release.wait(10)
            received.extend(request.call)
            request.call.finish()

        router.add(upload)
        site = ConnectionsGateway(gateway)
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)
        _wait_for_windows(client)
        set_estimate(site.connections[0].conn.bdpEstimator, DEFAULT_STREAM_WINDOW_SIZE)
        stream_id = client.start(b"/test.Window/Upload")

        # a quarter of the window in padding, which the server acknowledges
        for _ in range(64):
            client.conn.send_data(stream_id, b"", pad_length=255)
        client._flush()
        _read_until(client, lambda: _window_updates(client, stream_id))
        assert _window_updates(client, stream_id) == [64 * 256]

        message = encode_message(b"x" * LARGE)
        client.send(stream_id, message[:65535])
        client._read_pending()

        # the handler hasn't read: the stream's window is used up, the connection's window isn't
        assert client.conn.local_flow_control_window(stream_id) == 0
        assert client.conn.outbound_flow_control_window > 0
        assert site.connections[0].streams[stream_id]._window.size == 65535
        assert _window_updates(client, stream_id) == [64 * 256]
        assert not [e for e in client.events[0] if isinstance(e, h2.events.ConnectionTerminated)]

        release.set()
        client.send(stream_id, message[65535:], end_stream=True, timeout=10)
        response = client.response(stream_id, timeout=10)
        assert (b"grpc-status", b"0") in response.headers
        assert received == [b"x" * LARGE]

    @pytest.mark.parametrize("estimate", [200_000, 256 * 1024], ids=["estimate", "limit"])
    def test_window_grows_while_the_handler_keeps_up(
        self, serve_twisted_tcp_server, raw_client, router, gateway, estimate
    ):
        """A handler that waits for the client lets its call's window grow, up to the connection's estimate of the
        bandwidth-delay product, which ``streamWindowSize`` limits."""
        sizes = []

        @route("/test.Window/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            total = sum(len(message) for message in request.call)
            sizes.append(request.grpc_stream._stream._window.size)
            request.call.send(str(total).encode())
            request.call.finish()

        router.add(upload)
        site = ConnectionsGateway(gateway)
        site.streamWindowSize = 256 * 1024
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)
        _wait_for_windows(client)
        set_estimate(site.connections[0].conn.bdpEstimator, estimate)
        stream_id = client.start(b"/test.Window/Upload")

        client.send(stream_id, encode_message(b"x" * LARGE), end_stream=True, timeout=10)
        response = client.response(stream_id, timeout=10)

        assert response.data == encode_message(str(LARGE).encode())
        assert sizes == [estimate]
        assert max(_window_updates(client, stream_id)) > 65535

    def test_window_grows_while_a_polling_handler_keeps_up(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """A handler that polls for the client's data without waiting, and sleeps between the polls, waits for the
        data too: its call's window grows like that of a handler that blocks until the data arrives."""
        sizes = []

        @route("/test.Window/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            total = 0
            while True:
                try:
                    message = request.call.receive(timeout=0)
                except TimeoutError:
                    time.sleep(0.0002)
                    continue
                if message is None:
                    break
                total += len(message)
            sizes.append(request.grpc_stream._stream._window.size)
            request.call.send(str(total).encode())
            request.call.finish()

        router.add(upload)
        site = ConnectionsGateway(gateway)
        site.streamWindowSize = 256 * 1024
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)
        _wait_for_windows(client)
        set_estimate(site.connections[0].conn.bdpEstimator, 256 * 1024)
        stream_id = client.start(b"/test.Window/Upload")

        client.send(stream_id, encode_message(b"x" * LARGE), end_stream=True, timeout=10)
        response = client.response(stream_id, timeout=10)

        assert response.data == encode_message(str(LARGE).encode())
        assert sizes == [256 * 1024]

    def test_window_grows_with_the_round_trip(
        self, serve_twisted_tcp_server, latency_relay, router, gateway
    ):
        """An upload over a connection with a round trip of 20 ms grows the connection's estimate of the
        bandwidth-delay product, and the call's window with it, up to ``streamWindowSize``."""
        sizes = []

        @route("/test.Window/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            total = sum(len(message) for message in request.call)
            sizes.append(request.grpc_stream._stream._window.size)
            request.call.send(str(total).encode())
            request.call.finish()

        router.add(upload)
        site = ConnectionsGateway(gateway)
        server = serve_twisted_tcp_server(site)
        relay = latency_relay(server.port, rtt=0.02)
        size = 8 * 1024 * 1024

        with grpc.insecure_channel(f"127.0.0.1:{relay.port}") as channel:
            upload_call = channel.stream_unary("/test.Window/Upload")
            assert int(upload_call(iter([b"x" * 65536] * (size // 65536)), timeout=30)) == size

        assert site.connections[0].conn.bdpEstimator.bdp == DEFAULT_STREAM_WINDOW_SIZE
        assert sizes == [DEFAULT_STREAM_WINDOW_SIZE]

    @pytest.mark.parametrize(
        "stream_window, pings", [(None, True), (65535, False)], ids=["growing", "static"]
    )
    def test_pings_measure_the_round_trip(
        self, serve_twisted_tcp_server, raw_client, router, gateway, stream_window, pings
    ):
        """While data arrives, the server measures the bandwidth-delay product with PINGs of its own, but not if
        the windows can't grow."""

        @route("/test.Window/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            request.call.send(str(sum(len(message) for message in request.call)).encode())
            request.call.finish()

        router.add(upload)
        site = TwistedGateway(gateway, grpc=True)
        site.streamWindowSize = stream_window
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)
        _wait_for_windows(client)
        stream_id = client.start(b"/test.Window/Upload")

        client.send(stream_id, encode_message(b"x" * LARGE), end_stream=True, timeout=10)
        client.response(stream_id, timeout=10)

        received = [e.ping_data for e in client.events[0] if isinstance(e, h2.events.PingReceived)]
        assert (b"rolo-bdp" in received) is pings
        assert set(received) <= {b"rolo-bdp"}

    def test_small_unary_calls_send_no_pings(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """A measurement starts only once a DATA frame of the default size arrived: a series of small calls, which
        can't come close to the estimate, sends no PINGs. The client sends a call's data once the server dispatched
        it, since the data that arrives along with the HEADERS frame doesn't count, see
        ``TrailersH2Connection.receive_data``."""

        @route("/test.Window/Unary", methods=["GRPC"])
        def unary(request: GrpcRequest):
            request.call.send(request.call.receive())
            request.call.finish()

        router.add(unary)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)
        _wait_for_windows(client)

        streams = []
        for _ in range(50):
            stream_id = client.start(b"/test.Window/Unary")
            _round_trip(client)
            client.send(stream_id, encode_message(b"x" * 100), end_stream=True)
            streams.append(stream_id)
        end = time.monotonic() + 10
        while not all(
            any(isinstance(e, h2.events.StreamEnded) for e in client.events[stream_id])
            for stream_id in streams
        ):
            client.read(max(0.01, end - time.monotonic()))

        assert not any(isinstance(e, h2.events.PingReceived) for e in client.events[0])

    def test_window_updates_scale_with_the_windows(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """The server opens a stream's window once the handler consumed a quarter of it, and the connection's window
        once a quarter of it arrived: once the call's window grew, an upload of 8 MiB takes a few dozen WINDOW_UPDATE
        frames, not hundreds."""

        @route("/test.Window/Upload", methods=["GRPC"])
        def upload(request: GrpcRequest):
            request.call.send(str(sum(len(m) for m in request.call)).encode())
            request.call.finish()

        router.add(upload)
        site = ConnectionsGateway(gateway)
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)
        _wait_for_windows(client)
        set_estimate(site.connections[0].conn.bdpEstimator, DEFAULT_STREAM_WINDOW_SIZE)
        stream_id = client.start(b"/test.Window/Upload")
        size = 8 * 1024 * 1024
        body = encode_message(b"x" * LARGE) * (size // LARGE)

        client.send(stream_id, body, end_stream=True, timeout=10)
        response = client.response(stream_id, timeout=10)

        assert response.data == encode_message(str(size).encode())

        def updates(stream: int) -> int:
            return len([e for e in client.events[stream] if isinstance(e, h2.events.WindowUpdated)])

        # one WINDOW_UPDATE per 1 MiB of the connection's 4 MiB window, after the one that opened it
        assert updates(0) <= 1 + len(body) // (DEFAULT_CONNECTION_WINDOW_SIZE // 4)
        # one per 256 KiB of the stream's 1 MiB window at most, fewer if the handler consumes more at once, after the
        # ones while the window grew from 64 KiB, by a quarter each time
        assert updates(stream_id) <= len(body) // (DEFAULT_STREAM_WINDOW_SIZE // 4) + 16

    def test_http_upload_on_grpc_connection(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """Other requests on a connection that serves gRPC get twisted's windows for their streams, which twisted opens
        as it reads the body, also beyond the connection's window. Their windows don't grow, so the server doesn't
        measure the bandwidth-delay product with their data, and sends no PINGs."""

        @route("/upload", methods=["POST"])
        def upload(request: Request):
            return {"length": len(request.get_data())}

        router.add(upload)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)
        _wait_for_windows(client)
        size = DEFAULT_CONNECTION_WINDOW_SIZE + DEFAULT_STREAM_WINDOW_SIZE

        stream_id = client.start(
            b"/upload", method=b"POST", content_type=b"application/octet-stream"
        )
        client.send(stream_id, b"x" * size, end_stream=True, timeout=10)
        response = client.response(stream_id, timeout=10)

        assert json.loads(response.data) == {"length": size}
        assert not any(isinstance(e, h2.events.PingReceived) for e in client.events[0])

    @pytest.mark.parametrize("size", [65534, 2**31])
    def test_window_size_out_of_range(self, gateway, size):
        with pytest.raises(ValueError, match="streamWindowSize"):
            GrpcH2Connection(streamWindowSize=size)
        with pytest.raises(ValueError, match="connectionWindowSize"):
            GrpcH2Connection(connectionWindowSize=size)

        site = TwistedGateway(gateway, grpc=True)
        site.connectionWindowSize = size
        with pytest.raises(ValueError, match="connectionWindowSize"):
            site.buildH2Connection()

    def test_message_size_limit(self, serve_grpc_h2c, router, gateway):
        @route("/test.Limit/Unary", methods=["GRPC"])
        def unary(request: GrpcRequest):
            request.call.max_receive_message_length = 1000
            request.call.receive()
            request.call.finish()

        router.add(unary)
        channel, _ = serve_grpc_h2c(gateway)

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Limit/Unary")(b"x" * 1001, timeout=5)

        assert e.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED


class TestRequest:
    def test_request_attributes(self, serve_grpc_h2c, router, gateway):
        seen = {}

        @route("/test.Info/Get", methods=["GRPC"], host="grpc.example.com")
        def info(request: GrpcRequest):
            seen.update(
                method=request.method,
                path=request.path,
                host=request.host,
                authority=request.authority,
                service=request.grpc_service,
                grpc_method=request.grpc_method,
                metadata=request.metadata,
                scheme=request.scheme,
                remote_addr=request.remote_addr,
                content_type=request.headers.get("content-type"),
                server_protocol=request.environ["SERVER_PROTOCOL"],
                deadline=request.deadline,
            )
            # handlers can add initial metadata until the response starts
            request.call.initial_metadata.append(("x-echo-bin", request.metadata[-1][1]))
            request.call.finish()

        router.add(info)
        channel, _ = serve_grpc_h2c(gateway, [("grpc.default_authority", "grpc.example.com")])

        _, call = channel.unary_unary("/test.Info/Get").with_call(
            b"",
            timeout=5,
            metadata=[("x-custom", "value"), ("x-binary-bin", b"\x00\xffdata")],
        )

        assert seen["method"] == "GRPC"
        assert seen["path"] == "/test.Info/Get"
        assert seen["host"] == "grpc.example.com"
        assert seen["authority"] == "grpc.example.com"
        assert seen["service"] == "test.Info"
        assert seen["grpc_method"] == "Get"
        assert ("x-custom", "value") in seen["metadata"]
        assert ("x-binary-bin", b"\x00\xffdata") in seen["metadata"]
        assert not any(key in ("te", "content-type") for key, _ in seen["metadata"])
        assert seen["scheme"] == "http"
        assert seen["remote_addr"] == "127.0.0.1"
        assert seen["content_type"].startswith("application/grpc")
        assert seen["server_protocol"] == "HTTP/2"
        assert seen["deadline"] > time.monotonic()
        initial_metadata = [(m.key, m.value) for m in call.initial_metadata()]
        assert ("x-echo-bin", b"\x00\xffdata") in initial_metadata

    def test_tls_scheme(self, serve_twisted_tls_server, self_signed_cert, router, gateway):
        seen = {}

        @route("/test.Info/Scheme", methods=["GRPC"])
        def scheme(request: GrpcRequest):
            seen["scheme"] = request.scheme
            request.call.finish()

        router.add(scheme)
        server = serve_twisted_tls_server(TwistedGateway(gateway, grpc=True))
        credentials = grpc.ssl_channel_credentials(root_certificates=self_signed_cert[0])
        with grpc.secure_channel(
            f"127.0.0.1:{server.port}",
            credentials,
            [("grpc.ssl_target_name_override", "localhost")],
        ) as channel:
            channel.unary_unary("/test.Info/Scheme")(b"", timeout=5)

        assert seen["scheme"] == "https"


class TestStatus:
    @pytest.mark.parametrize(
        "error, code, details",
        [
            (GrpcError(StatusCode.NOT_FOUND, "no such thing"), "NOT_FOUND", "no such thing"),
            (Forbidden("go away"), "PERMISSION_DENIED", "go away"),
            (ValueError("oops"), "UNKNOWN", "Exception calling application: oops"),
        ],
        ids=["grpc-error", "http-exception", "exception"],
    )
    def test_exceptions(self, serve_grpc_h2c, router, gateway, error, code, details):
        @route("/test.Status/Raise", methods=["GRPC"])
        def raise_error(request: GrpcRequest):
            raise error

        router.add(raise_error)
        channel, _ = serve_grpc_h2c(gateway)

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Status/Raise")(b"", timeout=5)

        assert e.value.code() == getattr(grpc.StatusCode, code)
        assert e.value.details() == details

    def test_grpc_error_trailing_metadata(self, serve_grpc_h2c, router, gateway):
        @route("/test.Status/Details", methods=["GRPC"])
        def details(request: GrpcRequest):
            raise GrpcError(
                StatusCode.FAILED_PRECONDITION,
                "with details: 100%",
                [("grpc-status-details-bin", b"\x08\x09")],
            )

        router.add(details)
        channel, _ = serve_grpc_h2c(gateway)

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Status/Details")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        assert e.value.details() == "with details: 100%"
        assert ("grpc-status-details-bin", b"\x08\x09") in [
            (m.key, m.value) for m in e.value.trailing_metadata()
        ]

    def test_no_route_is_unimplemented(self, serve_grpc, gateway):
        channel = serve_grpc(gateway)

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Missing/Method")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNIMPLEMENTED
        assert e.value.details() == "Method not found: /test.Missing/Method"

    def test_endpoint_returns_without_finishing(self, serve_grpc_h2c, router, gateway):
        @route("/test.Status/Return", methods=["GRPC"])
        def returns(request: GrpcRequest):
            request.call.send(b"result")

        router.add(returns)
        channel, _ = serve_grpc_h2c(gateway)

        assert channel.unary_unary("/test.Status/Return")(b"", timeout=5) == b"result"

    def test_route_without_methods_is_unimplemented(self, serve_grpc_h2c, router, gateway):
        """A route without methods matches any HTTP method, but no gRPC call: its endpoint doesn't know gRPC, and
        would end the call with OK and no messages."""

        @route("/test.Plain/<path:path>")
        def plain(request: Request, path: str):
            return Response("plain", 200)

        router.add(plain)
        channel, _ = serve_grpc_h2c(gateway)

        with pytest.raises(grpc.RpcError) as e:
            list(channel.unary_stream("/test.Plain/ServerStreaming")(b"", timeout=5))

        assert e.value.code() == grpc.StatusCode.UNIMPLEMENTED
        assert e.value.details() == "Method not found: /test.Plain/ServerStreaming"

    def test_route_for_other_method_is_unimplemented(self, serve_grpc_h2c, router, gateway):
        """A route that matches the path, but not the GRPC method: for gRPC, the method doesn't exist."""

        @route("/test.Rest/<path:path>", methods=["POST"])
        def rest(request: Request, path: str):
            return "rest"

        router.add(rest)
        channel, _ = serve_grpc_h2c(gateway)

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Rest/Method")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNIMPLEMENTED
        assert e.value.details() == "Method not found: /test.Rest/Method"

    @pytest.mark.parametrize("raised", [True, False], ids=["raised", "response"])
    def test_method_not_allowed_is_unimplemented(self, serve_grpc_h2c, raised):
        def not_allowed(chain: HandlerChain, context: RequestContext, response: Response):
            if raised:
                raise MethodNotAllowed()
            chain.respond(405, "not allowed")

        channel, _ = serve_grpc_h2c(Gateway(request_handlers=[not_allowed]))

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Status/NotAllowed")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNIMPLEMENTED
        assert e.value.details() == "Method not found: /test.Status/NotAllowed"

    def test_listener_maps_method_not_allowed(self, serve_twisted_tcp_server):
        """``GrpcRequest.listener`` maps HTTP errors the same way as the gateway."""

        @GrpcRequest.listener
        def listener(request: GrpcRequest):
            raise MethodNotAllowed()

        site = TwistedGateway(Gateway())
        site.buildH2Connection = lambda: GrpcH2Connection(grpcListener=listener)
        server = serve_twisted_tcp_server(site)

        with grpc.insecure_channel(f"127.0.0.1:{server.port}") as channel:
            with pytest.raises(grpc.RpcError) as e:
                channel.unary_unary("/test.Listener/Method")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNIMPLEMENTED
        assert e.value.details() == "Method not found: /test.Listener/Method"

    def test_response_status_mapping(self, serve_grpc_h2c):
        """A handler chain that only knows HTTP responses still ends the call with a matching status."""

        def busy(chain: HandlerChain, context: RequestContext, response: Response):
            chain.respond(503, "try later")

        def add_header(chain: HandlerChain, context: RequestContext, response: Response):
            response.headers["X-Response-Header"] = "never sent"

        channel, _ = serve_grpc_h2c(
            Gateway(request_handlers=[busy], response_handlers=[add_header])
        )

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Status/Busy")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNAVAILABLE
        assert e.value.details() == "try later"
        assert "x-response-header" not in [m.key for m in e.value.initial_metadata()]
        assert "x-response-header" not in [m.key for m in e.value.trailing_metadata()]

    def test_exception_handler_finishes_call(self, serve_grpc_h2c):
        def fail(chain: HandlerChain, context: RequestContext, response: Response):
            raise KeyError("missing")

        def render(chain, exception, context: RequestContext, response: Response):
            context.request.call.finish(StatusCode.NOT_FOUND, f"rendered {exception}")

        channel, _ = serve_grpc_h2c(Gateway(request_handlers=[fail], exception_handlers=[render]))

        with pytest.raises(grpc.RpcError) as e:
            channel.unary_unary("/test.Status/Render")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.NOT_FOUND
        assert e.value.details() == "rendered 'missing'"

    def test_trailers_only(self, serve_twisted_tcp_server, raw_client, gateway):
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Missing/Method", end_stream=True)
        response = client.response(stream_id)

        assert response.headers == [
            (b":status", b"200"),
            (b"content-type", b"application/grpc"),
            (b"grpc-status", b"12"),
            (b"grpc-message", b"Method not found: /test.Missing/Method"),
        ]
        assert response.data == b""
        assert response.trailers is None


class TestPassthrough:
    def test_headers_and_trailers_are_sent_verbatim(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        seen = {}

        @route("/test.Raw/Forward", methods=["GRPC"])
        def forward(request: GrpcRequest):
            stream = request.grpc_stream
            seen["headers"] = stream.headers
            body = b""
            while (chunk := stream.receive()) is not None:
                body += chunk
            stream.send_headers(
                [
                    (b":status", b"200"),
                    (b"content-type", b"application/grpc"),
                    (b"grpc-accept-encoding", b"identity, deflate, gzip"),
                    (b"date", b"Mon, 07 Dec 2026 10:00:00 GMT"),
                    (b"alt-svc", b'h3=":443"; ma=2592000'),
                ]
            )
            stream.send_data(body)
            stream.send_trailers(
                [
                    (b"grpc-status", b"0"),
                    (b"grpc-status-details-bin", b"CAA"),
                    (b"content-disposition", b"attachment"),
                ]
            )

        @route("/test.Raw/TrailersOnly", methods=["GRPC"])
        def trailers_only(request: GrpcRequest):
            request.grpc_stream.send_trailers(
                [
                    (b":status", b"200"),
                    (b"content-type", b"application/grpc"),
                    (b"grpc-status", b"5"),
                    (b"grpc-message", b"Not%20found"),
                    (b"content-length", b"0"),
                    (b"content-disposition", b"attachment"),
                ]
            )

        router.add([forward, trailers_only])
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(
            b"/test.Raw/Forward",
            [(b"x-goog-request-params", b"name=projects%2Fp"), (b"grpc-timeout", b"10S")],
        )
        body = encode_message(b"a" * LARGE)
        client.send(stream_id, body, end_stream=True)
        response = client.response(stream_id, timeout=10)

        assert seen["headers"] == [
            (b":method", b"POST"),
            (b":scheme", b"http"),
            (b":path", b"/test.Raw/Forward"),
            (b":authority", b"localhost"),
            (b"content-type", b"application/grpc"),
            (b"te", b"trailers"),
            (b"x-goog-request-params", b"name=projects%2Fp"),
            (b"grpc-timeout", b"10S"),
        ]
        assert response.headers == [
            (b":status", b"200"),
            (b"content-type", b"application/grpc"),
            (b"grpc-accept-encoding", b"identity, deflate, gzip"),
            (b"date", b"Mon, 07 Dec 2026 10:00:00 GMT"),
            (b"alt-svc", b'h3=":443"; ma=2592000'),
        ]
        assert response.data == body
        assert response.trailers == [
            (b"grpc-status", b"0"),
            (b"grpc-status-details-bin", b"CAA"),
            (b"content-disposition", b"attachment"),
        ]
        assert response.reset is None

        stream_id = client.start(b"/test.Raw/TrailersOnly", end_stream=True)
        response = client.response(stream_id)

        assert response.headers == [
            (b":status", b"200"),
            (b"content-type", b"application/grpc"),
            (b"grpc-status", b"5"),
            (b"grpc-message", b"Not%20found"),
            (b"content-length", b"0"),
            (b"content-disposition", b"attachment"),
        ]
        assert response.trailers is None
        assert response.data == b""

    def test_reset_with_code(self, serve_twisted_tcp_server, raw_client, router, gateway):
        @route("/test.Raw/Reset", methods=["GRPC"])
        def reset(request: GrpcRequest):
            request.grpc_stream.send_headers([(b":status", b"200")])
            request.grpc_stream.reset(0x2)

        router.add(reset)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Raw/Reset", end_stream=True)
        response = client.response(stream_id)

        assert response.reset == 0x2

    def test_invalid_headers_are_rejected_before_sending(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """An invalid header block raises in the handler, and doesn't corrupt the connection's HPACK state."""
        errors = []

        @route("/test.Raw/Invalid", methods=["GRPC"])
        def invalid(request: GrpcRequest):
            for headers in (
                [(b":status", b"200"), (b"Upper-Case", b"value")],
                [(b"content-type", b"application/grpc"), (b":status", b"200")],
                [(b":status", b"200"), (b"connection", b"close")],
                [(b":status", b"200"), (b"x-header", b"line\r\nbreak")],
            ):
                with pytest.raises(ValueError) as e:
                    request.grpc_stream.send_headers(headers)
                errors.append(str(e.value))
            request.call.finish(StatusCode.OK)

        router.add(invalid)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Raw/Invalid", end_stream=True)
        response = client.response(stream_id)

        assert len(errors) == 4
        assert (b"grpc-status", b"0") in response.headers


class TestRobustness:
    def test_headers_without_status_are_rejected(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """h2 checks some header rules only after it encoded the block, which would corrupt the HPACK state of the
        connection, so such blocks are rejected before."""
        errors = []

        @route("/test.Robust/NoStatus", methods=["GRPC"])
        def no_status(request: GrpcRequest):
            for headers in (
                [(b"content-type", b"application/grpc"), (b"x-value", b"v" * 50)],
                [(b":status", b"200"), (b":path", b"/")],
            ):
                with pytest.raises(ValueError) as e:
                    request.grpc_stream.send_headers(headers)
                errors.append(e.value)
            with pytest.raises(ValueError):
                request.grpc_stream.send_trailers([(b"grpc-status", b"0")])
            request.call.finish(StatusCode.OK)

        @route("/test.Robust/Ok", methods=["GRPC"])
        def ok(request: GrpcRequest):
            request.call.send(b"fine")

        router.add([no_status, ok])
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Robust/NoStatus", end_stream=True)
        assert (b"grpc-status", b"0") in client.response(stream_id).headers
        stream_id = client.start(b"/test.Robust/Ok", end_stream=True)
        response = client.response(stream_id)

        assert len(errors) == 2
        assert response.data == encode_message(b"fine")

    def test_empty_data_frames_are_not_buffered(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        streams = []
        release = threading.Event()

        @route("/test.Robust/Slow", methods=["GRPC"])
        def slow(request: GrpcRequest):
            streams.append(request.grpc_stream._stream)
            release.wait(10)
            request.call.finish()

        router.add(slow)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Robust/Slow")
        for _ in range(100):
            for _ in range(1000):
                client.conn.send_data(stream_id, b"")
            # tiny frames are joined
            client.conn.send_data(stream_id, b"x")
            client._flush()
        time.sleep(0.5)
        queued = streams[0].inbound.qsize()
        release.set()

        assert queued <= 1

    def test_no_data_queued_beyond_connection_window(
        self, serve_twisted_tcp_server, raw_client, router, gateway, monkeypatch
    ):
        """Data queued beyond the client's connection window would keep twisted's sending loop spinning."""
        calls = []
        send = GrpcH2Connection._sendPrioritisedData

        def counting(self, *args):
            calls.append(1)
            return send(self, *args)

        monkeypatch.setattr(GrpcH2Connection, "_sendPrioritisedData", counting)

        @route("/test.Robust/Big", methods=["GRPC"])
        def big(request: GrpcRequest):
            request.call.send(b"x" * 200_000)
            request.call.finish()

        router.add(big)
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)
        # the client doesn't open its windows for now
        client.acknowledge = False
        streams = [client.start(b"/test.Robust/Big", end_stream=True) for _ in range(2)]
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            try:
                client.read(0.1)
            except TimeoutError:
                pass
        calls.clear()
        time.sleep(1)

        assert len(calls) < 100

        # the data still arrives once the client opens its windows
        client.acknowledge = True
        for stream_id in streams:
            for event in client.events[stream_id]:
                if isinstance(event, h2.events.DataReceived):
                    client.conn.acknowledge_received_data(event.flow_controlled_length, stream_id)
        client._flush()
        for stream_id in streams:
            response = client.response(stream_id, timeout=10)
            assert response.data == encode_message(b"x" * 200_000)
            assert response.trailers == [(b"grpc-status", b"0")]

    def test_stalled_http_response_does_not_hold_back_grpc(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """twisted queues the whole body of an HTTP response, also beyond the stream's window. Only the part within
        the stream's window competes for the connection's window: the rest leaves room for gRPC calls."""
        download_size = 2 * 1024 * 1024

        @route("/download", methods=["GET"])
        def download(request: Request):
            return Response(b"x" * download_size)

        @route("/test.Mixed/Unary", methods=["GRPC"])
        def unary(request: GrpcRequest):
            request.call.send(request.call.receive())
            request.call.finish()

        router.add([download, unary])
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)
        # a connection window larger than the download stream's window, which the client doesn't open again
        client.acknowledge = False
        client.conn.increment_flow_control_window(1024 * 1024 - 65535)
        client._flush()

        download_stream = client.start(
            b"/download", method=b"GET", content_type=None, end_stream=True
        )
        received = 0
        deadline = time.monotonic() + 5
        while received < 65535 and time.monotonic() < deadline:
            client.read(max(0.01, deadline - time.monotonic()))
            received = sum(
                e.flow_controlled_length
                for e in client.events[download_stream]
                if isinstance(e, h2.events.DataReceived)
            )
        # the download is stalled on its stream's window, with most of its body queued
        assert received == 65535

        grpc_stream = client.start(b"/test.Mixed/Unary")
        client.send(grpc_stream, encode_message(b"ping"), end_stream=True)
        response = client.response(grpc_stream)

        assert response.data == encode_message(b"ping")
        assert response.trailers == [(b"grpc-status", b"0")]


class TestIdleTimeout:
    """twisted times out connections that are idle for the site's ``timeOut``, 60 seconds by default, 1 second
    here."""

    def test_silent_grpc_stream_survives(self, serve_twisted_tcp_server, router, gateway):
        @route("/test.Idle/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            for message in request.call:
                request.call.send(message)

        router.add(bidi)
        site = TwistedGateway(gateway, grpc=True)
        site.timeOut = 1
        server = serve_twisted_tcp_server(site)
        echoed = threading.Event()

        def requests():
            yield b"one"
            _wait(echoed)
            # silent for longer than the timeout, like a StreamingPull while no messages flow
            time.sleep(3)
            yield b"two"

        responses = []
        with grpc.insecure_channel(f"127.0.0.1:{server.port}") as channel:
            for response in channel.stream_stream("/test.Idle/Bidi")(requests(), timeout=10):
                responses.append(response)
                echoed.set()

        assert responses == [b"one", b"two"]

    def test_connection_without_grpc_streams_times_out(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        @route("/hello", methods=["GET"])
        def hello(request: Request):
            return "hello"

        router.add(hello)
        site = TwistedGateway(gateway, grpc=True)
        site.timeOut = 1
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)

        stream_id = client.start(b"/hello", method=b"GET", content_type=None, end_stream=True)
        assert client.response(stream_id).data == b"hello"

        closed = False
        deadline = time.monotonic() + 5
        while not closed and time.monotonic() < deadline:
            try:
                client.read(0.5)
            except TimeoutError:
                continue
            except (ConnectionError, OSError):
                closed = True

        assert closed
        goaways = [e for e in client.events[0] if isinstance(e, h2.events.ConnectionTerminated)]
        assert [e.error_code for e in goaways] == [0]

    def test_unresponsive_client_times_out(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """A client that stops answering, like one behind a broken network, doesn't keep the connection open
        forever, even with a gRPC stream open."""
        outcome = {}
        done = threading.Event()

        @route("/test.Idle/Wait", methods=["GRPC"])
        def wait(request: GrpcRequest):
            try:
                request.call.receive(timeout=10)
            except CallCancelledError as e:
                outcome["error"] = e
            finally:
                done.set()

        router.add(wait)
        site = TwistedGateway(gateway, grpc=True)
        site.timeOut = 1
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)

        # the client never reads again, so it doesn't answer the server's ping
        client.start(b"/test.Idle/Wait")

        _wait(done, timeout=6)
        assert outcome["error"].code == StatusCode.CANCELLED


class _OwnThreadPoolGateway(TwistedGateway):
    """Runs the gRPC handlers in a threadpool of their own, which a test can stop like a server does on shutdown."""

    def __init__(self, gateway: Gateway, threadpool: ThreadPool):
        super().__init__(gateway, grpc=True)
        self.grpcThreadpool = threadpool

    def buildH2Connection(self) -> GrpcH2Connection:
        return GrpcH2Connection(grpcListener=self.grpcListener, threadpool=self.grpcThreadpool)


@pytest.fixture
def own_threadpool():
    threadpool = ThreadPool(minthreads=1, maxthreads=4, name="test-grpc-handlers")
    threadpool.start()
    yield threadpool
    if not threadpool.joined:
        _stop_threadpool(threadpool, timeout=5)


def _stop_threadpool(threadpool: ThreadPool, timeout: float) -> bool:
    """
    Stops the threadpool from another thread while the reactor runs, like a server that lets the requests in flight
    finish, and returns whether it stopped within the timeout. twisted's ``ThreadPool.stop`` waits for the threads
    without a timeout.
    """
    stopper = threading.Thread(target=threadpool.stop, daemon=True)
    stopper.start()
    stopper.join(timeout)
    return not stopper.is_alive()


class _StoppingThreadPool:
    """Like twisted's ``ThreadPool``: drops the work handed to it once it's marked as joined, and still does the work
    it accepted before, which a test runs with ``runAccepted``. ``joinOnAccept`` marks it as joined right after it
    accepted work, like a ``stop`` in another thread."""

    def __init__(self, joined: bool = False, joinOnAccept: bool = False):
        self.joined = joined
        self.joinOnAccept = joinOnAccept
        self.accepted = []

    def callInThread(self, fn, *args):
        if self.joined:
            return
        self.accepted.append((fn, args))
        if self.joinOnAccept:
            self.joined = True

    def runAccepted(self):
        for fn, args in self.accepted:
            fn(*args)


class TestDoneCallbacks:
    @staticmethod
    def _run(threadpool: _StoppingThreadPool) -> list:
        calls = []
        _runDoneCallback(
            threadpool, lambda: calls.append(threading.current_thread().name), "own-thread"
        )
        threadpool.runAccepted()
        for thread in threading.enumerate():
            if thread.name == "own-thread":
                thread.join(5)
        return calls

    def test_threadpool_runs_callback(self):
        assert self._run(_StoppingThreadPool()) == [threading.current_thread().name]

    def test_own_thread_once_threadpool_is_joined(self):
        assert self._run(_StoppingThreadPool(joined=True)) == ["own-thread"]

    def test_threadpool_joined_meanwhile(self):
        """Both the threadpool and a thread of its own get the callback, which runs once."""
        calls = self._run(_StoppingThreadPool(joinOnAccept=True))

        assert len(calls) == 1

    def test_threadpool_stopped_after_the_joined_check(self):
        """twisted's ``ThreadPool`` stopped between ``callInThread``'s check of ``joined`` and the handing over of the
        callback, which raises ``AlreadyQuit``: the callback runs in a thread of its own."""
        threadpool = _ThreadPoolStoppedAfterTheJoinedCheck(0, 2)
        threadpool.start()
        threadpool.stopOnCheck = True
        called = threading.Event()
        names = []

        def callback():
            names.append(threading.current_thread().name)
            called.set()

        _runDoneCallback(threadpool, callback, "own-thread")

        assert called.wait(5)
        assert names == ["own-thread"]


class _ThreadPoolStoppedAfterTheJoinedCheck(ThreadPool):
    """twisted's ``ThreadPool``, stopped right after a check of ``joined`` found it wasn't joined, once ``stopOnCheck``
    is set: like a ``stop`` in another thread right after ``callInThread`` checked it."""

    _joined = False
    stopOnCheck = False

    @property
    def joined(self) -> bool:
        joined = self._joined
        if self.stopOnCheck and not joined:
            self.stopOnCheck = False
            self.stop()
        return joined

    @joined.setter
    def joined(self, value: bool):
        self._joined = value


class TestShutdown:
    """A server that stops the threadpool before the reactor waits for the handlers' threads, which mustn't wait for
    the client."""

    def test_waiting_for_the_client_ends(
        self, serve_twisted_tcp_server, router, gateway, own_threadpool
    ):
        """The call ends once the threadpool was marked as joined, which drops any work handed to it: the done
        callbacks still run."""
        outcome = {}
        receiving = threading.Event()
        callback_called = threading.Event()

        @route("/test.Shutdown/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            request.call.add_done_callback(lambda call: callback_called.set())
            receiving.set()
            try:
                request.call.receive()
            except CallCancelledError as e:
                outcome["error"] = e
                raise

        router.add(bidi)
        server = serve_twisted_tcp_server(_OwnThreadPoolGateway(gateway, own_threadpool))
        unblock = threading.Event()

        def requests():
            unblock.wait(10)
            yield from ()

        with grpc.insecure_channel(f"127.0.0.1:{server.port}") as channel:
            responses = channel.stream_stream("/test.Shutdown/Bidi")(requests(), timeout=10)
            _wait(receiving)

            assert _stop_threadpool(own_threadpool, timeout=5), "the threadpool didn't stop"
            with pytest.raises(grpc.RpcError) as e:
                list(responses)
            unblock.set()

        assert e.value.code() == grpc.StatusCode.UNAVAILABLE
        assert e.value.details() == "Server shutting down"
        assert outcome["error"].code == StatusCode.UNAVAILABLE
        _wait(callback_called)

    def test_waiting_for_the_client_to_read_ends(
        self, serve_twisted_tcp_server, raw_client, router, gateway, own_threadpool
    ):
        """A handler blocked sending to a client that doesn't read: the queued data would hold up the status, so the
        stream is reset."""
        outcome = {}
        sending = threading.Event()

        @route("/test.Shutdown/Download", methods=["GRPC"])
        def download(request: GrpcRequest):
            sending.set()
            try:
                request.call.send(b"x" * LARGE)
            except CallCancelledError as e:
                outcome["error"] = e

        router.add(download)
        server = serve_twisted_tcp_server(_OwnThreadPoolGateway(gateway, own_threadpool))
        client = raw_client(server.port)
        # the client doesn't open its windows, so the handler blocks
        client.acknowledge = False
        stream_id = client.start(b"/test.Shutdown/Download", end_stream=True)
        _wait(sending)

        assert _stop_threadpool(own_threadpool, timeout=5), "the threadpool didn't stop"
        response = client.response(stream_id)

        assert response.reset == h2.errors.ErrorCodes.CANCEL
        assert outcome["error"].code == StatusCode.UNAVAILABLE

    def test_calls_that_dont_wait_finish(
        self, serve_twisted_tcp_server, router, gateway, own_threadpool
    ):
        """Only waiting is cut short: a call whose handler is busy while the threadpool is being stopped finishes, and
        its done callbacks run."""
        busy = threading.Event()
        release = threading.Event()
        callback_called = threading.Event()

        @route("/test.Shutdown/Unary", methods=["GRPC"])
        def unary(request: GrpcRequest):
            request.call.add_done_callback(lambda call: callback_called.set())
            message = request.call.receive()
            busy.set()
            release.wait(5)
            request.call.send(message)
            request.call.finish()

        router.add(unary)
        server = serve_twisted_tcp_server(_OwnThreadPoolGateway(gateway, own_threadpool))

        with grpc.insecure_channel(f"127.0.0.1:{server.port}") as channel:
            future = channel.unary_unary("/test.Shutdown/Unary").future(b"hello", timeout=10)
            _wait(busy)
            stopper = threading.Thread(target=own_threadpool.stop, daemon=True)
            stopper.start()
            # the handler is still busy, and isn't waiting for the client
            time.sleep(1)
            release.set()

            assert future.result() == b"hello"
            stopper.join(5)
            assert not stopper.is_alive()
            _wait(callback_called)

    @staticmethod
    def _call_rejected(serve_twisted_tcp_server, router, gateway, threadpool) -> threading.Event:
        """Makes a unary call that the threadpool gets while it's being stopped, which must end with an
        ``UNAVAILABLE`` status, and returns the event the handler sets if it runs."""
        handled = threading.Event()

        @route("/test.Shutdown/Unary", methods=["GRPC"])
        def unary(request: GrpcRequest):
            handled.set()
            request.call.finish()

        router.add(unary)
        server = serve_twisted_tcp_server(_OwnThreadPoolGateway(gateway, threadpool))

        with grpc.insecure_channel(f"127.0.0.1:{server.port}") as channel:
            with pytest.raises(grpc.RpcError) as e:
                channel.unary_unary("/test.Shutdown/Unary")(b"hello", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNAVAILABLE
        assert e.value.details() == "Server shutting down"
        return handled

    def test_calls_arriving_once_stopped_end(
        self, serve_twisted_tcp_server, router, gateway, own_threadpool
    ):
        """A threadpool marked as joined drops the handler of a call that arrives: the call doesn't wait for it."""
        assert _stop_threadpool(own_threadpool, timeout=5), "the threadpool didn't stop"

        handled = self._call_rejected(serve_twisted_tcp_server, router, gateway, own_threadpool)

        assert not handled.is_set()

    def test_calls_arriving_while_stopping_end(self, serve_twisted_tcp_server, router, gateway):
        """twisted's ``ThreadPool`` stopped between ``callInThread``'s check of ``joined`` and the handing over of the
        handler, which raises ``AlreadyQuit`` in the reactor thread."""
        threadpool = _ThreadPoolStoppedAfterTheJoinedCheck(minthreads=1, maxthreads=4)
        threadpool.start()
        threadpool.stopOnCheck = True
        try:
            handled = self._call_rejected(serve_twisted_tcp_server, router, gateway, threadpool)
        finally:
            if not threadpool.joined:
                _stop_threadpool(threadpool, timeout=5)

        assert not handled.is_set()

    def test_calls_accepted_while_stopping_end(self, serve_twisted_tcp_server, router, gateway):
        """A threadpool marked as joined right after it accepted the handler of a call still runs it, unless the call
        ended first: then the handler doesn't start."""
        threadpool = _StoppingThreadPool(joinOnAccept=True)

        handled = self._call_rejected(serve_twisted_tcp_server, router, gateway, threadpool)
        threadpool.runAccepted()

        assert not handled.is_set()


class TestMixedConnection:
    def test_grpc_and_http_on_one_connection(
        self, serve_twisted_tcp_server, raw_client, router, gateway
    ):
        """An open bidi call doesn't keep regular requests on the same connection from being served."""
        release = threading.Event()

        @route("/test.Mixed/Bidi", methods=["GRPC"])
        def bidi(request: GrpcRequest):
            request.call.send(request.call.receive())
            release.wait(10)
            request.call.finish()

        @route("/hello", methods=["GET"])
        def hello(request: Request):
            return {"protocol": request.environ["SERVER_PROTOCOL"], "method": request.method}

        @route("/test.Mixed/Post", methods=["POST"])
        def post(request: Request):
            return {"method": request.method, "content_type": request.content_type}

        router.add([bidi, hello, post])
        server = serve_twisted_tcp_server(TwistedGateway(gateway, grpc=True))
        client = raw_client(server.port)

        grpc_stream = client.start(b"/test.Mixed/Bidi")
        client.send(grpc_stream, encode_message(b"ping"))
        while not any(isinstance(e, h2.events.DataReceived) for e in client.events[grpc_stream]):
            client.read()

        get_stream = client.start(b"/hello", method=b"GET", content_type=None, end_stream=True)
        # gRPC-Web is served through WSGI, like any other request
        web_stream = client.start(
            b"/test.Mixed/Post", content_type=b"application/grpc-web+proto", end_stream=True
        )

        assert json.loads(client.response(get_stream).data) == {
            "protocol": "HTTP/2",
            "method": "GET",
        }
        assert json.loads(client.response(web_stream).data) == {
            "method": "POST",
            "content_type": "application/grpc-web+proto",
        }

        release.set()
        client.send(grpc_stream, b"", end_stream=True)
        response = client.response(grpc_stream)
        assert response.data == encode_message(b"ping")
        assert response.trailers == [(b"grpc-status", b"0")]

    def test_grpc_disabled_by_default(self, serve_twisted_tcp_server, raw_client, router, gateway):
        """Without gRPC enabled, a gRPC call is an HTTP request like any other, served through WSGI."""

        @route("/test.Disabled/Method", methods=["POST"])
        def method(request: Request):
            return Response(b"from wsgi", status=200, mimetype="application/grpc")

        router.add(method)
        site = TwistedGateway(gateway)
        assert site.grpcListener is None
        assert type(site.buildH2Connection()) is RoloH2Connection
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Disabled/Method", end_stream=True)
        response = client.response(stream_id)

        assert (b":status", b"200") in response.headers
        assert response.data == b"from wsgi"
        assert response.trailers is None


class TestConnection:
    def test_alpn_and_prior_knowledge_build_grpc_connection(self, gateway):
        site = TwistedGateway(gateway, grpc=True)
        protocol = site.buildProtocol(IPv4Address("TCP", "127.0.0.1", 12345))
        assert isinstance(protocol, PriorKnowledgeHTTPChannelProtocol)

        connection = protocol._buildH2Connection()

        assert isinstance(connection, GrpcH2Connection)
        assert connection.grpcListener is site.grpcListener
        assert isinstance(connection.conn, TrailersH2Connection)

    @requires_reset_limits
    def test_gateway_keeps_twisted_reset_limits_by_default(self, gateway):
        connection = TwistedGateway(gateway, grpc=True).buildH2Connection()

        assert connection._resetTokenBurst == H2Connection._resetTokenBurst
        assert connection._resetTokenRate == H2Connection._resetTokenRate

    @requires_reset_limits
    @pytest.mark.parametrize("burst, dropped", [(6, False), (5, True)])
    def test_reset_limits_of_gateway(
        self, serve_twisted_tcp_server, raw_client, router, gateway, burst, dropped
    ):
        """twisted drops a connection whose client resets too many streams, which gRPC clients do for every call
        they cancel. The gateway passes its limits on to the connection."""

        @route("/test.Reset/Wait", methods=["GRPC"])
        def wait(request: GrpcRequest):
            try:
                request.call.receive()
            except CallCancelledError:
                pass

        @route("/test.Reset/Echo", methods=["GRPC"])
        def echo(request: GrpcRequest):
            request.call.send(request.call.receive())
            request.call.finish()

        router.add([wait, echo])
        site = TwistedGateway(gateway, grpc=True)
        site.resetTokenBurst = burst
        # no refill, so the limit doesn't depend on timing
        site.resetTokenRate = 0
        server = serve_twisted_tcp_server(site)
        client = raw_client(server.port)

        for _ in range(6):
            stream_id = client.start(b"/test.Reset/Wait")
            client.conn.reset_stream(stream_id, h2.errors.ErrorCodes.CANCEL)
            client._flush()

        if dropped:
            goaways = []
            deadline = time.monotonic() + 5
            while not goaways and time.monotonic() < deadline:
                try:
                    client.read(0.5)
                except TimeoutError:
                    pass
                goaways = [
                    e for e in client.events[0] if isinstance(e, h2.events.ConnectionTerminated)
                ]
            assert [e.error_code for e in goaways] == [h2.errors.ErrorCodes.ENHANCE_YOUR_CALM]
        else:
            stream_id = client.start(b"/test.Reset/Echo")
            client.send(stream_id, encode_message(b"still there"), end_stream=True)
            response = client.response(stream_id)
            assert response.data == encode_message(b"still there")
            assert response.trailers == [(b"grpc-status", b"0")]

    @requires_reset_limits
    def test_reset_limits_are_configurable(self):
        connection = GrpcH2Connection(resetTokenBurst=5, resetTokenRate=1.5)

        assert connection._resetTokenBurst == 5
        assert connection._resetTokenRate == 1.5
        assert connection._resetTokens == 5
        # the class defaults are untouched
        assert H2Connection._resetTokenBurst == GrpcH2Connection._resetTokenBurst


def test_twisted_http2_internals():
    """
    The gRPC support builds on private parts of twisted's HTTP/2 implementation. If this test fails after a twisted
    upgrade, check ``rolo.serving.twisted_grpc`` against the new twisted version.
    """
    # the attributes and methods GrpcH2Connection and GrpcStream use or override
    connection = H2Connection()
    for attribute in (
        "conn",
        "streams",
        "priority",
        "_outboundStreamQueues",
        "_streamCleanupCallbacks",
        "_reactor",
    ):
        assert hasattr(connection, attribute), attribute
    # the reset limits GrpcH2Connection configures, which twisted added in 26.10. if a later version changes them,
    # RESET_LIMITS_SUPPORTED turns false, and the gateway's reset limits would be ignored
    twisted_version = tuple(int(part) for part in twisted.__version__.split(".")[:2])
    assert RESET_LIMITS_SUPPORTED == (twisted_version >= (26, 10))
    if RESET_LIMITS_SUPPORTED:
        for attribute in ("_resetTokenBurst", "_resetTokenRate", "_resetTokens"):
            assert hasattr(connection, attribute), attribute
    assert type(connection.conn) is h2.connection.H2Connection
    assert hasattr(connection.conn, "config")
    for method in (
        "_requestReceived",
        "_requestAborted",
        "_requestDone",
        "_streamIsActive",
        "_tryToWriteControlData",
        "_isSecure",
        "endRequest",
        "abortRequest",
        "writeDataToStream",
        "remainingOutboundWindow",
        "getPeer",
        "getHost",
    ):
        assert callable(getattr(H2Connection, method, None)), method

    # the stream interface H2Connection calls
    stream_methods = {
        "receiveDataChunk",
        "requestComplete",
        "connectionLost",
        "windowUpdated",
        "flowControlBlocked",
    }
    source = inspect.getsource(H2Connection)
    called = {m for m in stream_methods if f".{m}(" in source}
    assert called == stream_methods
    for method in stream_methods:
        assert callable(getattr(GrpcStream, method)), method

    # twisted ends streams with ``self.conn.end_stream``, which TrailersH2Connection overrides
    assert "self.conn.end_stream(stream)" in inspect.getsource(H2Connection._sendPrioritisedData)
    # the stream cleanup callback fires with the stream ID
    assert "cleanupCallback.callback(streamID)" in inspect.getsource(H2Connection._requestDone)
    # streams are only created in ``_requestReceived``
    assert source.count("H2Stream(") == 1
    assert "H2Stream(" in inspect.getsource(H2Connection._requestReceived)
    # the stream reset event carries the client's error code
    assert "error_code" in inspect.getsource(H2Connection._requestAborted)

    # GrpcH2Connection.availableOutboundWindow counts the data twisted queued, up to the end of stream marker
    assert hasattr(_http2, "_END_STREAM_SENTINEL")
    assert isinstance(connection.conn.outbound_flow_control_window, int)
    assert callable(H2Connection._sendPrioritisedData)

    # the proxy's upstream connection keeps h2 open after a GOAWAY (_DrainingStateMachine), and keeps the frames
    # not sent yet, which h2 drops in ``_receive_goaway_frame``
    transitions = h2.connection.H2ConnectionStateMachine._transitions
    goaway = (h2.connection.ConnectionState.CLIENT_OPEN, h2.connection.ConnectionInputs.RECV_GOAWAY)
    assert goaway in transitions
    goaway_source = inspect.getsource(h2.connection.H2Connection._receive_goaway_frame)
    assert "self.clear_outbound_data_buffer()" in goaway_source
    assert "self.state_machine.process_input" in goaway_source

    # the ALPN switch to HTTP/2 that PriorKnowledgeHTTPChannelProtocol takes over
    generic_source = inspect.getsource(twisted_http._GenericHTTPChannelProtocol.dataReceived)
    assert "H2Connection()" in generic_source
    assert "_negotiatedProtocol" in generic_source
    assert hasattr(_http2, "H2Stream")
