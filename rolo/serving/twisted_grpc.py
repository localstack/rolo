"""
Native gRPC serving through twisted's HTTP/2 implementation. Requires twisted with HTTP/2 support
(``twisted[http2]``).

twisted can't serve gRPC by itself: it never sends HTTP/2 trailers, and it renders a request only once the client has
sent the whole body, which buffers client streaming and deadlocks bidirectional streaming. WSGI can't express
trailers or full duplex either. So gRPC calls bypass ``twisted.web.http.Request`` and WSGI entirely, the same way
websockets do: ``GrpcH2Connection`` hands every gRPC stream to a ``GrpcStream``, which dispatches the call to a
``GrpcListener`` in a worker thread as soon as the request headers arrive. The listener talks to the stream through
a ``TwistedGrpcStreamAdapter``, which schedules everything onto the reactor thread.

These classes build on private parts of twisted's ``H2Connection`` (``_requestReceived``, ``conn``, ``streams``,
``_outboundStreamQueues``, ``_streamCleanupCallbacks``, ``priority`` and ``_requestDone``), which
``tests/serving/test_twisted_grpc.py`` checks, so a twisted upgrade that changes them fails loudly.
"""

import logging
import threading
import time
import typing as t
from collections import deque
from io import BytesIO
from queue import Empty
from urllib.parse import unquote_to_bytes

import h2.config
import h2.errors
import h2.events
import h2.exceptions
import h2.settings
import priority
from twisted._threads import AlreadyQuit
from twisted.internet.defer import Deferred
from twisted.python import threadable
from twisted.python.failure import Failure
from twisted.web._http2 import _END_STREAM_SENTINEL

from rolo.grpc.adapter import GrpcEnvironment, GrpcListener, GrpcStreamAdapter
from rolo.grpc.errors import CallCancelledError
from rolo.grpc.protocol import (
    GRPC_METHOD,
    RawHeaders,
    is_grpc_request,
    parse_timeout,
    status_trailers,
    validate_headers,
)
from rolo.grpc.status import StatusCode
from rolo.serving.twisted_h2 import (
    BdpEstimator,
    ClampedWindowH2Connection,
    ForwardedData,
    RoloH2Connection,
    StreamReceiveWindow,
    check_window_size,
    open_connection_window,
)

LOG = logging.getLogger(__name__)

ErrorCodes = h2.errors.ErrorCodes


class TrailersH2Connection(ClampedWindowH2Connection):
    """
    The ``h2`` connection state machine of a ``GrpcH2Connection``, which reports a negative flow-control window as 0
    like the one of every ``RoloH2Connection``, see ``ClampedWindowH2Connection``. twisted ends every stream with
    ``self.conn.end_stream(streamID)``, which sends an empty DATA frame with the END_STREAM flag. When trailers are
    pending for the stream, this sends them instead: a second HEADERS frame with END_STREAM, or the only one when no
    response headers were sent ("Trailers-Only").
    """

    pendingTrailers: dict[int, RawHeaders]
    grpcStreams: set[int]
    """The streams of gRPC calls, which the server may end before the client ended the request."""
    windowSettingsChanged: bool
    """Set when the client changed its initial window size, which changes the send windows of all streams without a
    WINDOW_UPDATE frame."""
    bdpEstimator: BdpEstimator
    """Estimates the bandwidth-delay product from the received data."""

    def __init__(self, config: h2.config.H2Configuration, streamWindowSize: int):
        """
        :param config: the configuration of the h2 connection
        :param streamWindowSize: the largest window of a gRPC call's stream, which limits the estimate
        """
        super().__init__(config=config)
        self.pendingTrailers = {}
        self.grpcStreams = set()
        self.windowSettingsChanged = False
        self.bdpEstimator = BdpEstimator(self, streamWindowSize)

    def end_stream(self, stream_id: int) -> None:
        # twisted's sending loop calls this without error handling, and stops for good on an error, which would
        # leave every stream of the connection hanging
        trailers = self.pendingTrailers.pop(stream_id, None)
        try:
            if trailers is None:
                super().end_stream(stream_id)
            else:
                self.send_headers(stream_id, trailers, end_stream=True)
        except h2.exceptions.ProtocolError as e:
            LOG.warning("could not end HTTP/2 stream %s: %s", stream_id, e)
            self._resetQuietly(stream_id, ErrorCodes.INTERNAL_ERROR)
            return

        if stream_id in self.grpcStreams:
            stream = self.streams.get(stream_id)
            if stream is not None and not stream.closed:
                # the client hasn't ended the request yet. like gRPC servers do, tell it to stop sending without an
                # error (RFC 9113, section 8.1). this also makes h2 discard the data still in flight, which twisted
                # couldn't deliver anymore once the stream is cleaned up.
                self._resetQuietly(stream_id, ErrorCodes.NO_ERROR)

    def _resetQuietly(self, stream_id: int, error_code: int):
        try:
            self.reset_stream(stream_id, error_code)
        except h2.exceptions.ProtocolError:
            pass

    def receive_data(self, data):
        events = super().receive_data(data)
        # only the data of gRPC calls counts, since the windows of other requests don't grow. that of a call whose
        # HEADERS frame came along doesn't either, since twisted dispatches the call only after this: a small unary
        # call sends no PING. twisted writes the PING it may send with the rest, at the end of
        # ``H2Connection.dataReceived``
        self.bdpEstimator.eventsReceived(events, self.grpcStreams)
        for event in events:
            if (
                isinstance(event, h2.events.RemoteSettingsChanged)
                and h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings
            ):
                self.windowSettingsChanged = True
        return events


DEFAULT_STREAM_WINDOW_SIZE = 1024 * 1024
"""The default size the receive window of each stream of a connection that serves gRPC may grow to, in bytes, see
``GrpcH2Connection.streamWindowSize``. Like the 1 MiB of grpc-java and of Go's HTTP/2 server, which have windows of
this size from the start."""

DEFAULT_CONNECTION_WINDOW_SIZE = 4 * 1024 * 1024
"""The default receive window of a connection that serves gRPC, in bytes, which all its streams share."""

RESET_LIMITS_SUPPORTED = hasattr(RoloH2Connection, "_resetTokenBurst")
"""Whether twisted limits the stream resets a client sends on an HTTP/2 connection (Rapid Reset, CVE-2023-44487),
which it does from 26.10 on. Older versions don't limit them at all, so ``GrpcH2Connection`` has no limits to
configure."""


class GrpcH2Connection(RoloH2Connection):
    """
    A ``RoloH2Connection`` that serves gRPC calls itself, and all other requests as twisted does. A request is a gRPC
    call if it's a ``POST`` with an ``application/grpc`` content type; gRPC-Web is not gRPC. The connection:

    * hands gRPC calls to a ``GrpcStream`` instead of an ``H2Stream`` with a ``twisted.web.http.Request``.
    * sends the trailers of gRPC calls, see ``TrailersH2Connection``.
    * resets streams with an error code, see ``abortRequest``.
    * acknowledges the data of gRPC calls on the connection level as it arrives, and on the stream level once the
      handler consumed it. A gRPC handler that reads slowly then holds back its own stream, but not the others on
      the connection.
    * grows the flow-control window of a gRPC call beyond HTTP/2's default 64 KiB while its handler keeps up, as far
      as the round trip needs, see ``streamWindowSize``, and receives with a larger window for the connection, see
      ``connectionWindowSize``.
    * makes the limits of twisted's Rapid Reset protection (CVE-2023-44487) configurable, since gRPC clients reset a
      stream for every cancelled call or exceeded deadline. ``TwistedGateway`` passes its ``resetTokenBurst`` and
      ``resetTokenRate`` on. twisted has these limits from 26.10 on, see ``RESET_LIMITS_SUPPORTED``.
    * keeps connections with open gRPC streams from timing out while the client is still there, see
      ``timeoutConnection``.
    """

    grpcListener: GrpcListener | None
    """The listener that handles the gRPC calls. Without one, gRPC calls are served like any other request."""

    streamWindowSize: int = DEFAULT_STREAM_WINDOW_SIZE
    """The size the receive window of each gRPC call may grow to, in bytes. The window is how much a client may send
    on a call before the handler consumed it, so an upload gets at most about one window per round trip, and a handler
    that stops reading holds up to one window, for each of the up to 100 concurrent calls of a connection.

    Every stream starts with HTTP/2's default window of 65,535 bytes, which the server keeps advertising as
    ``SETTINGS_INITIAL_WINDOW_SIZE``, so the requests that aren't gRPC calls get twisted's windows. The window of a
    gRPC call grows only while its handler keeps up with the client, waiting for its data, by as much as the handler
    read (see ``StreamReceiveWindow``), and only as far as the connection's bandwidth-delay product needs, which the
    server estimates with PINGs (see ``BdpEstimator``): a handler that doesn't read holds no more than 65,535 bytes
    of its call. HTTP/2 can't shrink a stream's window, so a handler that read and then stops holds up to the window
    its call grew to. With 65,535, the windows don't grow, and the server sends no PINGs for them."""

    connectionWindowSize: int = DEFAULT_CONNECTION_WINDOW_SIZE
    """The receive window of the connection in bytes, which all its streams share: the uploads of all calls together
    get at most about this much per round trip. The server opens it right after the connection is made. The data of
    gRPC calls is acknowledged on the connection level as it arrives, so this doesn't limit how much the server holds,
    the windows of the streams do, see ``streamWindowSize``."""

    def __init__(
        self,
        reactor=None,
        grpcListener: GrpcListener | None = None,
        threadpool=None,
        resetTokenBurst: int | None = None,
        resetTokenRate: float | None = None,
        streamWindowSize: int | None = None,
        connectionWindowSize: int | None = None,
    ):
        """
        :param reactor: the reactor, by default the global one
        :param grpcListener: the listener that handles gRPC calls
        :param threadpool: the threadpool the listener runs in, by default the reactor's
        :param resetTokenBurst: the number of stream resets the client may send in a burst, see
            ``H2Connection._resetTokenBurst``. Ignored before twisted 26.10, see ``RESET_LIMITS_SUPPORTED``.
        :param resetTokenRate: the number of stream resets per second the client may send in the long run, see
            ``H2Connection._resetTokenRate``. Ignored before twisted 26.10.
        :param streamWindowSize: the size the receive window of each gRPC call may grow to, see ``streamWindowSize``
        :param connectionWindowSize: the receive window of the connection, see ``connectionWindowSize``
        :raises ValueError: if a window is smaller than HTTP/2's default 65,535 bytes, or larger than HTTP/2 allows
        """
        if resetTokenBurst is not None:
            self._resetTokenBurst = resetTokenBurst
        if resetTokenRate is not None:
            self._resetTokenRate = resetTokenRate
        if streamWindowSize is not None:
            check_window_size("streamWindowSize", streamWindowSize)
            self.streamWindowSize = streamWindowSize
        if connectionWindowSize is not None:
            check_window_size("connectionWindowSize", connectionWindowSize)
            self.connectionWindowSize = connectionWindowSize
        super().__init__(reactor)
        # nothing was sent yet: ``connectionMade`` initiates the connection
        self.conn = TrailersH2Connection(self.conn.config, self.streamWindowSize)
        self.grpcListener = grpcListener
        self._threadpool = threadpool
        self._unacknowledgedConnectionBytes = 0
        self._idlePingSent = False

    @property
    def connectionWindowAckThreshold(self) -> int:
        """The number of received bytes of gRPC calls after which the connection's flow-control window is opened: a
        quarter of the window."""
        return self.connectionWindowSize // 4

    def connectionMade(self):
        super().connectionMade()
        open_connection_window(self.conn, self.connectionWindowSize)
        self.transport.write(self.conn.data_to_send())

    def dataReceived(self, data):
        # anything from the client shows it's still there, see ``timeoutConnection``
        self._idlePingSent = False
        super().dataReceived(data)
        if self.conn.windowSettingsChanged:
            self.conn.windowSettingsChanged = False
            for stream in list(self.streams.values()):
                if isinstance(stream, GrpcStream):
                    stream.windowUpdated()

    def _handleWindowUpdate(self, event: h2.events.WindowUpdated):
        if event.stream_id:
            stream = self.streams.get(event.stream_id)
            if isinstance(stream, GrpcStream):
                stream.windowIncremented(event.delta)
        super()._handleWindowUpdate(event)

    def timeoutConnection(self):
        """
        twisted times out a connection that received and sent nothing for ``timeOut`` seconds (60 by default), even
        with streams open. gRPC streams may stay silent for much longer, like a Pub/Sub StreamingPull while no messages
        flow. While a gRPC stream is open, the connection pings the client instead, like gRPC servers do with
        keepalive pings, and times out only if the client didn't answer, or send anything else, until the next
        timeout. Connections without gRPC streams time out as before.
        """
        if self.conn.grpcStreams and not self._idlePingSent:
            try:
                self.conn.ping(b"rolo-idl")
            except h2.exceptions.ProtocolError:
                super().timeoutConnection()
                return
            self._idlePingSent = True
            self._tryToWriteControlData()
            # restarts the timeout, which already fired
            self.setTimeout(self.timeOut)
            return
        super().timeoutConnection()

    def _requestReceived(self, event: h2.events.RequestReceived):
        if self.grpcListener is None or not is_grpc_request(event.headers):
            return super()._requestReceived(event)

        # the same bookkeeping as ``H2Connection._requestReceived``, but with a ``GrpcStream``
        streamID = event.stream_id
        stream = GrpcStream(streamID, self, event.headers)
        self.streams[streamID] = stream
        self.conn.grpcStreams.add(streamID)
        cleanupCallback = Deferred()
        cleanupCallback.addCallback(stream.streamDone)
        self._streamCleanupCallbacks[streamID] = cleanupCallback
        self._outboundStreamQueues[streamID] = deque()
        try:
            self.priority.insert_stream(streamID)
        except priority.DuplicateStreamError:
            # a PRIORITY frame arrived before the HEADERS frame, see ``H2Connection._requestReceived``
            pass
        else:
            self.priority.block(streamID)

        stream.dispatch(self.grpcListener, self._getThreadpool())

    def _getThreadpool(self):
        if self._threadpool is None:
            self._threadpool = self._reactor.getThreadPool()
        return self._threadpool

    def _requestAborted(self, event: h2.events.StreamReset):
        stream = self.streams.get(event.stream_id)
        if stream is None:
            # twisted already cleaned up the stream, ``H2Connection._requestAborted`` would raise a KeyError
            return
        if isinstance(stream, GrpcStream):
            stream.resetCode = event.error_code
        super()._requestAborted(event)

    def _requestDone(self, streamID: int):
        super()._requestDone(streamID)
        # the data still queued for the stream was dropped, and no longer counts against the connection's window
        # (see ``availableOutboundWindow``), which the client won't open by itself for data it never received
        for stream in list(self.streams.values()):
            if isinstance(stream, GrpcStream):
                stream.windowUpdated()

    def endRequestWithTrailers(self, streamID: int, trailers: RawHeaders):
        """
        Ends the stream with the given trailers, once all data queued before was sent.

        :param streamID: the ID of the stream
        :param trailers: the trailers, or the whole response if no headers were sent
        """
        self.conn.pendingTrailers[streamID] = trailers
        self.endRequest(streamID)

    def abortRequest(self, streamID: int, errorCode: int = ErrorCodes.NO_ERROR):
        """
        Resets the stream with ``RST_STREAM`` and the given error code, and cleans up its state. twisted's
        ``H2Connection.abortRequest`` always uses ``NO_ERROR``, while gRPC cancels a call with ``CANCEL``.

        :param streamID: the ID of the stream
        :param errorCode: the HTTP/2 error code
        """
        if not self._streamIsActive(streamID):
            return
        self.conn.pendingTrailers.pop(streamID, None)
        try:
            self.conn.reset_stream(streamID, errorCode)
        except h2.exceptions.ProtocolError:
            # the stream or the connection is closed already
            pass
        stillActive = self._tryToWriteControlData()
        if stillActive:
            self._requestDone(streamID)

    def acknowledgeConnectionData(self, length: int):
        """
        Opens the connection's flow-control window for data of a gRPC call, which is acknowledged on the connection
        level as it arrives, and on the stream level once the handler consumed it.

        :param length: the flow-controlled length of the received data
        """
        if length <= 0:
            return
        self._unacknowledgedConnectionBytes += length
        if self._unacknowledgedConnectionBytes < self.connectionWindowAckThreshold:
            return
        increment = self._unacknowledgedConnectionBytes
        self._unacknowledgedConnectionBytes = 0
        try:
            self.conn.increment_flow_control_window(increment)
        except h2.exceptions.ProtocolError:
            # the connection is closed
            return
        self._tryToWriteControlData()

    def availableOutboundWindow(self, streamID: int) -> int:
        """
        The number of bytes that can be queued for the stream right now, without exceeding the client's flow-control
        windows. Unlike ``remainingOutboundWindow``, this accounts for the data queued for all streams against the
        connection's window. Data queued beyond a window keeps twisted's sending loop spinning until the client
        opens the window.

        Of the data queued for a stream, only as much as the stream's own window allows counts against the
        connection's window: the rest can't be sent before the client opens the stream's window. twisted queues the
        whole body of an HTTP response, also beyond the stream's window, so a stalled download would otherwise hold
        back the gRPC calls on the same connection.

        :param streamID: the ID of the stream
        :return: the number of bytes
        """
        streamQueued = 0
        sendableQueued = 0
        for queuedStreamID, queue in self._outboundStreamQueues.items():
            queued = sum(len(chunk) for chunk in queue if chunk is not _END_STREAM_SENTINEL)
            if queuedStreamID == streamID:
                streamQueued = queued
            if not queued:
                continue
            try:
                window = self.conn.local_flow_control_window(queuedStreamID)
            except h2.exceptions.ProtocolError:
                # h2 has closed the stream, which sends nothing anymore
                window = 0
            sendableQueued += min(queued, window)
        return min(
            self.conn.local_flow_control_window(streamID) - streamQueued,
            self.conn.outbound_flow_control_window - sendableQueued,
        )

    def isSecure(self) -> bool:
        """Returns whether the connection uses TLS."""
        try:
            # like ``HeaderPreservingHTTPChannel.isSecure``, for transports that wrap the TLS transport
            return bool(self.transport.isSecure())
        except AttributeError:
            return self._isSecure()


END_OF_REQUEST = object()
"""Queued for the handler when the client ended the request."""

STREAM_CLOSED = object()
"""Queued for the handler when the call ended, so a blocked ``receive`` wakes up."""


class InboundBuffer:
    """
    The queue of a ``GrpcStream`` for its handler thread: ``(data, flowControlledLength)`` chunks and markers. Data
    chunks queued one after another are joined, so the buffer holds no more than the stream's flow-control window,
    however small the client's DATA frames are.
    """

    def __init__(self):
        self._items = deque()
        self._condition = threading.Condition()

    def put(self, item):
        with self._condition:
            last = self._items[-1] if self._items else None
            if isinstance(item, tuple) and isinstance(last, list):
                if not isinstance(last[0], bytearray):
                    last[0] = bytearray(last[0])
                last[0] += item[0]
                last[1] += item[1]
            elif isinstance(item, tuple):
                self._items.append(list(item))
            else:
                self._items.append(item)
            self._condition.notify()

    def get(self, timeout: float = None):
        """Returns the next item, waiting at most ``timeout`` seconds for one, or raises ``queue.Empty``."""
        with self._condition:
            if not self._condition.wait_for(lambda: self._items, timeout):
                raise Empty
            return self._pop()

    def get_nowait(self):
        with self._condition:
            if not self._items:
                raise Empty
            return self._pop()

    def _pop(self):
        item = self._items.popleft()
        if isinstance(item, list):
            data, flowControlledLength = item
            return bytes(data) if isinstance(data, bytearray) else data, flowControlledLength
        return item

    def qsize(self) -> int:
        return len(self._items)


def _discard(item):
    pass


class GrpcStream:
    """
    One gRPC call on a ``GrpcH2Connection``, in place of twisted's ``H2Stream``. It implements the methods
    ``H2Connection`` calls on its streams (``receiveDataChunk``, ``requestComplete``, ``connectionLost``,
    ``windowUpdated`` and ``flowControlBlocked``), and the sending side for the ``TwistedGrpcStreamAdapter``. All of
    it runs on the reactor thread.

    Inbound data is queued for the handler thread. The stream's flow-control window is opened once the handler
    consumed the data, so the queue never holds more than the stream's window, which grows while the handler keeps
    up, see ``dataConsumed``. Outbound data is written
    only as far as the client's flow-control window allows, ``writeData`` returns a ``Deferred`` that fires once all
    of it was handed to the connection.
    """

    streamID: int
    headers: RawHeaders
    """The request headers as received, pseudo-headers included."""
    inbound: InboundBuffer
    """Data chunks with their flow-controlled length, and the ``END_OF_REQUEST`` and ``STREAM_CLOSED`` markers, for
    the handler thread."""
    headersSent: bool
    ended: bool
    """Whether the call was ended from the server side: the trailers were queued, the stream was reset, the deadline
    expired, or the server shuts down."""
    closed: bool
    """Whether the connection cleaned up the stream. Nothing can be sent or received anymore."""
    cancelCode: StatusCode | None
    """Set to ``CANCELLED``, ``DEADLINE_EXCEEDED``, or ``UNAVAILABLE`` when the server shuts down, if the call ended
    before the handler ended it."""
    resetCode: int | None
    """The error code of the client's ``RST_STREAM``, if it sent one."""
    localResetCode: int | None
    """The error code of the server's ``RST_STREAM``, if it reset the stream."""
    responseHeaders: RawHeaders | None
    """The response headers as sent."""
    responseTrailers: RawHeaders | None
    """The trailers as sent, or the whole response if it was a Trailers-Only response."""
    requestEnded: bool
    deadline: float | None
    enforceDeadline: bool

    def __init__(self, streamID: int, connection: GrpcH2Connection, headers):
        self.streamID = streamID
        self.headers = [(bytes(name), bytes(value)) for name, value in headers]
        self.inbound = InboundBuffer()
        self.headersSent = False
        self.ended = False
        self.closed = False
        self.cancelCode = None
        self.resetCode = None
        self.localResetCode = None
        self.responseHeaders = None
        self.responseTrailers = None
        self.requestEnded = False
        self.deadline = None
        self.enforceDeadline = True
        self._conn = connection
        self._reactor = connection._reactor
        self._threadpool = None
        self._deadlineCall = None
        self._pendingWrite: tuple[memoryview, Deferred] | None = None
        self._window = StreamReceiveWindow(connection.conn.local_settings.initial_window_size)
        self._sentData = ForwardedData()
        self._acknowledgementListener: t.Callable[[int], None] | None = None
        self._doneCallbacks: list[t.Callable[[], None]] | None = []
        self._closedMarkerQueued = False
        self._consumer: t.Callable[[t.Any], None] | None = None

    def dispatch(self, listener: GrpcListener, threadpool):
        """
        Arms the deadline timer, and calls the listener in the threadpool. If the threadpool may have dropped the
        listener because it's being stopped (see ``_callInThread``), the call ends with an ``UNAVAILABLE`` status,
        unless a worker thread started the listener first.
        """
        self._threadpool = threadpool
        for name, value in self.headers:
            if name == b"grpc-timeout":
                try:
                    timeout = parse_timeout(value)
                except ValueError:
                    LOG.debug("ignoring invalid grpc-timeout %r", value)
                    break
                self.deadline = time.monotonic() + timeout
                self._deadlineCall = self._reactor.callLater(timeout, self._deadlineExpired)
                break

        environment = self._buildEnvironment()
        once = _Once()

        def run():
            if once.claim():
                listener(environment)

        if _callInThread(threadpool, run) and once.claim():
            # the handler never runs, so a client may retry the call on another server. the call ends on the next
            # reactor turn: twisted still handles the other events of the data that came with the headers, and would
            # fail to find the stream if it closed now
            self._reactor.callLater(0, self.shutDown)

    def _buildEnvironment(self) -> GrpcEnvironment:
        pseudoHeaders = {}
        headers = []
        for name, value in self.headers:
            if name.startswith(b":"):
                pseudoHeaders[name] = value
            else:
                headers.append((name, value))

        # like twisted's ``H2Stream``, the ``:authority`` pseudo-header becomes the host header
        authority = pseudoHeaders.get(b":authority")
        if authority is not None:
            headers = [(b"host", authority)] + [(k, v) for k, v in headers if k != b"host"]

        rawPath = pseudoHeaders.get(b":path", b"/")
        path, _, query = rawPath.partition(b"?")
        peer = self._conn.getPeer()
        host = self._conn.getHost()
        serverName = _hostname(authority) if authority else getattr(host, "host", "")

        environ = {
            "REQUEST_METHOD": GRPC_METHOD,
            "SCRIPT_NAME": "",
            "PATH_INFO": unquote_to_bytes(path).decode("latin-1"),
            "QUERY_STRING": query.decode("latin-1"),
            "RAW_URI": rawPath.decode("latin-1"),
            "REQUEST_URI": rawPath.decode("latin-1"),
            "SERVER_NAME": serverName,
            "SERVER_PORT": str(getattr(host, "port", "")),
            "SERVER_PROTOCOL": "HTTP/2",
            "REMOTE_ADDR": str(getattr(peer, "host", "")),
            "REMOTE_PORT": str(getattr(peer, "port", "")),
            "CONTENT_TYPE": "",
            "CONTENT_LENGTH": "",
        }
        for name, value in headers:
            key = name.decode("latin-1").upper().replace("-", "_")
            if key == "CONTENT_TYPE":
                environ["CONTENT_TYPE"] = value.decode("latin-1")
                continue
            if key == "CONTENT_LENGTH":
                environ["CONTENT_LENGTH"] = value.decode("latin-1")
                continue
            key = "HTTP_" + key
            if key in environ:
                environ[key] += "," + value.decode("latin-1")
            else:
                environ[key] = value.decode("latin-1")

        environ.update(
            {
                "wsgi.version": (1, 0),
                "wsgi.url_scheme": "https" if self._conn.isSecure() else "http",
                "wsgi.run_once": False,
                "wsgi.multithread": True,
                "wsgi.multiprocess": False,
                "wsgi.errors": BytesIO(),
                "wsgi.input": BytesIO(),
                "rolo.headers": headers,
                "rolo.grpc": TwistedGrpcStreamAdapter(self),
            }
        )
        return environ

    # methods called by the H2Connection

    def receiveDataChunk(self, data: bytes, flowControlledLength: int):
        self._conn.acknowledgeConnectionData(flowControlledLength)
        if self.ended or self.closed:
            # no one reads anymore
            return
        if not data:
            # an empty frame, maybe with padding: there's nothing for the handler, but it may count against the
            # stream's window. the handler reads nothing, so the window doesn't grow for it
            self.dataDiscarded(flowControlledLength)
            return
        self._deliver((data, flowControlledLength))

    def requestComplete(self):
        self.requestEnded = True
        if self.ended or self.closed:
            return
        self._deliver(END_OF_REQUEST)

    def connectionLost(self, reason: Failure):
        # the connection calls ``streamDone`` right after, through ``_requestDone``
        if not self.ended and self.cancelCode is None:
            self.cancelCode = StatusCode.CANCELLED
        self._wakeUp()

    def windowUpdated(self):
        self._writePending()

    def flowControlBlocked(self):
        # ``writeData`` writes only as much as the window allows
        pass

    def streamDone(self, streamID: int) -> int:
        """Called once the connection cleaned up the stream, through ``H2Connection._requestDone``."""
        self.closed = True
        self._cancelDeadline()
        self._conn.conn.pendingTrailers.pop(self.streamID, None)
        self._conn.conn.grpcStreams.discard(self.streamID)
        if not self.ended and self.cancelCode is None:
            self.cancelCode = StatusCode.CANCELLED
        self._wakeUp()

        callbacks, self._doneCallbacks = self._doneCallbacks, None
        for fn in callbacks or ():
            self._runCallback(fn)
        return streamID

    # inbound

    def _deliver(self, item):
        """Hands inbound data and markers to the handler thread, or to the reactor-level consumer."""
        consumer = self._consumer
        if consumer is None:
            self.inbound.put(item)
            return
        try:
            consumer(item)
        except Exception:
            # this runs in the connection's ``dataReceived``: an error there would drop the whole connection
            LOG.exception("error in the consumer of gRPC stream %s", self.streamID)
            self._consumer = _discard
            self.reset(ErrorCodes.INTERNAL_ERROR)

    def takeOver(self, consumer: t.Callable[[t.Any], None]):
        """
        Hands the inbound side of the stream to a consumer on the reactor thread, instead of the handler thread. The
        consumer receives what was queued for the handler so far, and from then on every ``(data,
        flowControlledLength)`` chunk, and the ``END_OF_REQUEST`` and ``STREAM_CLOSED`` markers. It opens the
        stream's flow-control window itself, with ``dataConsumed``, ``dataForwarded`` for data it passes on to another
        HTTP/2 peer, or ``dataDiscarded`` for data it drops.

        :param consumer: the consumer
        """
        self._consumer = consumer
        while True:
            try:
                item = self.inbound.get_nowait()
            except Empty:
                break
            consumer(item)

    def dataConsumed(self, length: int, waited: bool):
        """
        Opens the stream's flow-control window once the handler consumed data, see
        ``GrpcH2Connection.acknowledgeConnectionData``, and grows it while the handler keeps up, see
        ``StreamReceiveWindow``.

        :param length: the flow-controlled length of the consumed data
        :param waited: whether the handler, or the consumer the stream was handed to, had to wait for the data,
            having consumed everything before
        """
        if self.closed or self.requestEnded or length <= 0:
            return
        self._openWindow(self._window.consumed(length, waited, self._conn.conn.bdpEstimator.bdp))

    def dataForwarded(self, length: int, waited: bool):
        """
        Opens the stream's flow-control window once the consumer the stream was handed to (see ``takeOver``) passed
        data on to another HTTP/2 peer, which took it into its own window. The window grows while the consumer keeps
        up, but only by the data the peer acknowledged meanwhile, see ``forwardedDataAcknowledged``: a peer that
        doesn't read gets no more than its own window holds, and the stream's window doesn't grow for it.

        :param length: the flow-controlled length of the forwarded data
        :param waited: whether the consumer had to wait for the data, having forwarded everything before
        """
        if self.closed or self.requestEnded or length <= 0:
            return
        self._openWindow(self._window.forwarded(length, waited, self._conn.conn.bdpEstimator.bdp))

    def forwardedDataAcknowledged(self, length: int):
        """
        Called when the peer the data was forwarded to acknowledged some of it with a WINDOW_UPDATE frame, see
        ``ForwardedData``. The stream's window grows by it the next time it's opened.

        :param length: the number of acknowledged bytes
        """
        self._window.acknowledged(length)

    def dataDiscarded(self, length: int):
        """Opens the stream's flow-control window for data no one reads, like the padding of DATA frames, without
        growing it."""
        if self.closed or self.requestEnded or length <= 0:
            return
        self._openWindow(self._window.discarded(length, self._conn.conn.bdpEstimator.bdp))

    def onDataAcknowledged(self, listener: t.Callable[[int], None]):
        """
        Calls ``listener`` on the reactor thread whenever the client acknowledged response data sent on the stream
        with a WINDOW_UPDATE frame, with the number of bytes acknowledged, see ``ForwardedData``: the client read
        them. A proxy grows the window of its stream to the upstream by it.

        :param listener: the listener
        """
        self._acknowledgementListener = listener

    def windowIncremented(self, increment: int):
        """Called by the connection when the client sent a WINDOW_UPDATE frame for the stream, before
        ``windowUpdated``."""
        acknowledged = self._sentData.windowIncremented(increment)
        if acknowledged and self._acknowledgementListener is not None:
            self._acknowledgementListener(acknowledged)

    def _openWindow(self, increment: int):
        if not increment:
            return
        try:
            self._conn.conn.increment_flow_control_window(increment, self.streamID)
        except (h2.exceptions.ProtocolError, KeyError):
            # h2 has closed the stream already
            return
        self._conn._tryToWriteControlData()

    # outbound

    def _checkSendable(self):
        if self.cancelCode is not None:
            raise self.cancelledError()
        if self.ended or self.closed:
            raise ValueError("the call has already ended")

    def sendHeaders(self, headers: RawHeaders):
        self._checkSendable()
        if self.headersSent:
            raise ValueError("the response headers were already sent")
        try:
            self._conn.conn.send_headers(self.streamID, headers)
        except h2.exceptions.StreamClosedError as e:
            raise CallCancelledError(StatusCode.CANCELLED, "Stream closed") from e
        except h2.exceptions.ProtocolError as e:
            # the connection is closing (like after an idle timeout), or h2 rejected the headers halfway through
            # encoding them, after the checks of ``validate_headers``. its HPACK state can't be trusted anymore then.
            LOG.warning("closing HTTP/2 connection after error sending headers: %s", e)
            self._conn.transport.loseConnection()
            raise CallCancelledError(StatusCode.CANCELLED, f"Connection closed: {e}") from e
        self.headersSent = True
        self.responseHeaders = headers
        self._conn._tryToWriteControlData()

    def writeData(self, data: bytes) -> Deferred:
        self._checkSendable()
        if not self.headersSent:
            raise ValueError("the response headers have to be sent before data")
        if self._pendingWrite is not None:
            raise ValueError("data is still being sent")
        d = Deferred()
        if not data:
            d.callback(None)
            return d
        self._pendingWrite = (memoryview(data), d)
        self._writePending()
        return d

    def _writePending(self):
        if self._pendingWrite is None or self.closed:
            return
        view, d = self._pendingWrite
        try:
            window = self._conn.availableOutboundWindow(self.streamID)
        except h2.exceptions.ProtocolError:
            # h2 has closed the stream, the connection cleans it up right after
            return
        if window <= 0:
            return
        chunk = bytes(view[:window])
        self._conn.writeDataToStream(self.streamID, chunk)
        self._sentData.sent(len(chunk))
        if len(view) > window:
            self._pendingWrite = (view[window:], d)
        else:
            self._pendingWrite = None
            d.callback(None)

    def sendTrailers(self, trailers: RawHeaders):
        self._checkSendable()
        if self._pendingWrite is not None:
            raise ValueError("data is still being sent")
        self.ended = True
        self.responseTrailers = trailers
        self._cancelDeadline()
        self._conn.endRequestWithTrailers(self.streamID, trailers)
        self._wakeUp()

    def endStream(self):
        """Ends the stream without trailers, with an empty DATA frame, once all data queued before was sent."""
        self._checkSendable()
        if self._pendingWrite is not None:
            raise ValueError("data is still being sent")
        self.ended = True
        self._cancelDeadline()
        self._conn.endRequest(self.streamID)
        self._wakeUp()

    def reset(self, errorCode: int):
        if self.ended or self.closed or self.cancelCode is not None:
            return
        self.ended = True
        self.localResetCode = errorCode
        self._cancelDeadline()
        self._conn.abortRequest(self.streamID, errorCode)
        self._wakeUp()

    # termination

    def _deadlineExpired(self):
        self._deadlineCall = None
        if self.enforceDeadline:
            self._cancel(StatusCode.DEADLINE_EXCEEDED)

    def shutDown(self):
        """Ends the call because the server shuts down, see ``TwistedGrpcStreamAdapter``."""
        self._cancel(StatusCode.UNAVAILABLE)

    def _cancel(self, code: StatusCode):
        """Ends the call from the server side with the given status, unless it ended already."""
        if self.ended or self.closed or self.cancelCode is not None:
            return
        self.cancelCode = code
        self.ended = True
        self._cancelDeadline()
        if self._pendingWrite is not None or self._conn._outboundStreamQueues.get(self.streamID):
            # the status would have to wait for the queued data, which a client that stopped reading never takes
            self.localResetCode = ErrorCodes.CANCEL
            self._conn.abortRequest(self.streamID, ErrorCodes.CANCEL)
        else:
            trailers = status_trailers(
                code, self.cancelledError().details, trailers_only=not self.headersSent
            )
            self.responseTrailers = trailers
            self._conn.endRequestWithTrailers(self.streamID, trailers)
        self._wakeUp()

    def _cancelDeadline(self):
        if self._deadlineCall is not None and self._deadlineCall.active():
            self._deadlineCall.cancel()
        self._deadlineCall = None

    def cancelledError(self) -> CallCancelledError:
        """Creates the error raised in the handler thread for a cancelled call."""
        code = self.cancelCode or StatusCode.CANCELLED
        if code == StatusCode.DEADLINE_EXCEEDED:
            details = "Deadline Exceeded"
        elif code == StatusCode.UNAVAILABLE:
            details = "Server shutting down"
        elif self.resetCode is not None:
            details = f"Stream reset by the client with error code {self.resetCode}"
        else:
            details = "Call cancelled"
        return CallCancelledError(code, details, self.resetCode)

    def _wakeUp(self):
        """Wakes up a handler that is blocked sending or receiving."""
        if self._pendingWrite is not None:
            _, d = self._pendingWrite
            self._pendingWrite = None
            if self.cancelCode is not None:
                d.errback(self.cancelledError())
            else:
                d.errback(ValueError("the call has already ended"))
        if not self._closedMarkerQueued:
            self._closedMarkerQueued = True
            self._deliver(STREAM_CLOSED)

    def addDoneCallback(self, fn: t.Callable[[], None]):
        if self._doneCallbacks is None:
            self._runCallback(fn)
        else:
            self._doneCallbacks.append(fn)

    def _runCallback(self, fn: t.Callable[[], None]):
        _runDoneCallback(self._threadpool, fn, name=f"grpc-done-callback-{self.streamID}")


def _runDoneCallback(threadpool, fn: t.Callable[[], None], name: str):
    """
    Runs a done callback in a worker thread of the threadpool, or in a thread of its own if the threadpool may have
    dropped it (see ``_callInThread``), since the reactor still ends calls while the threadpool is being stopped. If
    both threads get the callback, the first of them runs it.

    :param threadpool: the threadpool the call's handler ran in
    :param fn: the callback
    :param name: the name of the thread of its own, if the callback needs one
    """
    once = _Once()

    def run():
        if once.claim():
            _callSafely(fn)

    if _callInThread(threadpool, run):
        threading.Thread(target=run, name=name).start()


def _callInThread(threadpool, fn: t.Callable[[], None]) -> bool:
    """
    Hands the function to the threadpool, and returns whether the threadpool may have dropped it. twisted's
    ``ThreadPool.stop`` marks the pool as joined before it waits for its threads, and from then on drops the work
    handed to it. It can also mark the pool as joined, and quit its workers, after ``callInThread`` checked it and
    before it handed them the work: then ``callInThread`` raises ``AlreadyQuit``. The pool still does the work it
    accepted before, so the function may run even if this returns ``True``.

    :param threadpool: the threadpool
    :param fn: the function to call in a worker thread
    :return: whether the threadpool was marked as joined, so it may have dropped the function
    """
    try:
        threadpool.callInThread(fn)
    except AlreadyQuit:
        return True
    return getattr(threadpool, "joined", False)


class _Once:
    """Lets only the first of the threads that claim it go on, for work that more than one thread may get."""

    def __init__(self):
        self._claimed = False
        self._lock = threading.Lock()

    def claim(self) -> bool:
        """Returns whether this is the first claim."""
        with self._lock:
            claimed, self._claimed = self._claimed, True
        return not claimed


def _callSafely(fn: t.Callable[[], None]):
    try:
        fn()
    except Exception:
        LOG.exception("error in done callback of gRPC call")


def _hostname(authority: bytes) -> str:
    authority = authority.decode("latin-1")
    if authority.startswith("["):
        return authority[: authority.find("]") + 1]
    host, sep, port = authority.rpartition(":")
    if sep and port.isdigit():
        return host
    return authority


class TwistedGrpcStreamAdapter(GrpcStreamAdapter):
    """
    The ``GrpcStreamAdapter`` of a ``GrpcStream``, used from the handler's thread. twisted is not thread-safe, so
    every operation is scheduled onto the reactor thread, and the blocking ones wait for it to complete. Waiting
    ends with a ``CallCancelledError`` if the reactor stops, or the threadpool that runs the handler is being stopped,
    see ``_giveUpIfShuttingDown``.
    """

    def __init__(self, stream: GrpcStream):
        self._stream = stream
        self._reactor = stream._reactor
        self._requestEnded = False
        self._waited = False
        self.received = False
        """Whether the handler received anything from the stream."""

    @property
    def headers(self) -> RawHeaders:
        return self._stream.headers

    @property
    def deadline(self) -> float | None:
        return self._stream.deadline

    @property
    def headers_sent(self) -> bool:
        return self._stream.headersSent

    @property
    def done(self) -> bool:
        stream = self._stream
        return stream.ended or stream.closed or stream.cancelCode is not None

    @property
    def cancelled(self) -> bool:
        return self._stream.cancelCode is not None

    @property
    def response_headers(self) -> RawHeaders | None:
        return self._stream.responseHeaders

    @property
    def response_trailers(self) -> RawHeaders | None:
        return self._stream.responseTrailers

    @property
    def reset_code(self) -> int | None:
        stream = self._stream
        return stream.resetCode if stream.resetCode is not None else stream.localResetCode

    @property
    def enforce_deadline(self) -> bool:
        return self._stream.enforceDeadline

    @enforce_deadline.setter
    def enforce_deadline(self, value: bool):
        self._stream.enforceDeadline = value

    def _mode(self) -> str:
        """
        How to call into the reactor-side stream from the current thread:

        * ``direct``: this is the reactor thread, or no reactor ever ran, so there's no reactor thread to race with.
        * ``schedule``: the reactor runs in another thread, which has to make the call.
        * ``stopped``: the reactor ran in another thread, and stopped or is shutting down. During shutdown, the
          reactor thread still disconnects all connections, so calling directly would race with it.
        """
        if threadable.isInIOThread():
            return "direct"
        if self._reactor.running:
            return "schedule"
        if threadable.ioThread is None:
            return "direct"
        return "stopped"

    def _callFromThread(self, f: t.Callable, *args):
        mode = self._mode()
        if mode == "schedule":
            self._reactor.callFromThread(f, *args)
        elif mode == "direct":
            f(*args)

    def _blockingCall(self, f: t.Callable, *args):
        """
        Like ``blockingCallFromThread``, but gives up when the reactor stops, which would otherwise leave the thread
        waiting forever.
        """
        mode = self._mode()
        if mode == "direct":
            return self._callDirectly(f, *args)
        if mode == "stopped":
            raise CallCancelledError(StatusCode.CANCELLED, "Server shut down")

        done = threading.Event()
        outcome = []

        def _complete(result):
            outcome.append(result)
            done.set()

        def _run():
            try:
                result = f(*args)
            except BaseException:
                _complete(Failure())
                return
            if isinstance(result, Deferred):
                result.addBoth(_complete)
            else:
                _complete(result)

        self._reactor.callFromThread(_run)
        while not done.wait(0.5):
            self._giveUpIfShuttingDown()
        result = outcome[0]
        if isinstance(result, Failure):
            result.raiseException()
        return result

    @staticmethod
    def _callDirectly(f: t.Callable, *args):
        """Calls ``f`` in the current thread, which is the reactor thread, or there's no running reactor."""
        result = f(*args)
        if not isinstance(result, Deferred):
            return result
        outcome = []
        result.addBoth(outcome.append)
        if not outcome:
            raise RuntimeError("operation would block the reactor thread")
        if isinstance(outcome[0], Failure):
            outcome[0].raiseException()
        return outcome[0]

    def receive(self, timeout: float = None) -> bytes | None:
        stream = self._stream
        if stream.cancelCode is not None:
            raise stream.cancelledError()
        if self._requestEnded:
            return None

        self.received = True
        item = self._get(timeout)

        if item is END_OF_REQUEST:
            self._requestEnded = True
            return None
        if item is STREAM_CLOSED:
            # keep the marker for the next call
            stream.inbound.put(item)
            if stream.cancelCode is not None:
                raise stream.cancelledError()
            return None

        data, flowControlledLength = item
        waited, self._waited = self._waited, False
        self._callFromThread(stream.dataConsumed, flowControlledLength, waited)
        return data

    def _get(self, timeout: float | None):
        """Waits for the next inbound item, and gives up when the reactor stops. Sets ``_waited`` if the buffer was
        empty, so the handler had to wait for the next item, until ``receive`` hands that item to the handler: a
        handler that polls with a short timeout waits for the item too, over several calls."""
        try:
            return self._stream.inbound.get_nowait()
        except Empty:
            self._waited = True
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            wait = 0.5 if end is None else min(0.5, max(0.0, end - time.monotonic()))
            try:
                return self._stream.inbound.get(timeout=wait)
            except Empty:
                pass
            if end is not None and time.monotonic() >= end:
                raise TimeoutError(f"no data received from the gRPC client within {timeout}s")
            self._giveUpIfShuttingDown()

    def _giveUpIfShuttingDown(self):
        """
        Called by a handler that has been waiting for half a second, for the client or the reactor. Raises a
        ``CallCancelledError`` if the server shuts down, so the handler's thread ends:

        * the reactor stopped: the connections are gone, so the call is over.
        * the threadpool that runs the handler is being stopped, while the reactor still runs. A server that lets the
          requests in flight finish stops the threadpool before the reactor, and waits for the threadpool's threads,
          which would otherwise wait for the client until the stop gave up on them, or forever. The call ends with an
          ``UNAVAILABLE`` status, or a reset if response data is still queued. Only waiting is cut short, so calls
          that don't wait for the client finish as usual.
        """
        if self._mode() == "stopped":
            raise CallCancelledError(StatusCode.CANCELLED, "Server shut down")
        # twisted's ``ThreadPool.stop`` marks the pool as joined before it waits for the threads
        if getattr(self._stream._threadpool, "joined", False):
            self._callFromThread(self._stream.shutDown)
            raise CallCancelledError(StatusCode.UNAVAILABLE, "Server shutting down")

    def send_headers(self, headers: RawHeaders):
        self._blockingCall(self._stream.sendHeaders, validate_headers(headers))

    def send_data(self, data: bytes):
        self._blockingCall(self._stream.writeData, data)

    def send_trailers(self, trailers: RawHeaders):
        trailers = validate_headers(trailers, trailers=self._stream.headersSent)
        self._blockingCall(self._stream.sendTrailers, trailers)

    def reset(self, error_code: int = ErrorCodes.CANCEL):
        try:
            self._blockingCall(self._stream.reset, error_code)
        except CallCancelledError:
            pass

    def add_done_callback(self, fn: t.Callable[[], None]):
        if self._mode() == "stopped":
            # the call is over, and the threadpool that would run the callback is stopping
            _callSafely(fn)
            return
        self._callFromThread(self._stream.addDoneCallback, fn)
