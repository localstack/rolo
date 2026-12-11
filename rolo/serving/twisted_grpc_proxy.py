"""
Forwards gRPC calls served through ``rolo.serving.twisted_grpc`` to an upstream gRPC server, at the HTTP/2 stream level.
The proxy doesn't terminate gRPC: headers, data and trailers go through verbatim in both directions, and so do
stream resets. Everything runs on the reactor thread, so a forwarded call holds no worker thread, however long it
lives.
"""

import logging
from collections import deque
from urllib.parse import urlsplit

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings
from twisted.internet.endpoints import HostnameEndpoint, connectProtocol
from twisted.internet.interfaces import ITCPTransport
from twisted.internet.protocol import Protocol
from twisted.python.failure import Failure

from rolo.grpc.errors import CallCancelledError
from rolo.grpc.protocol import RawHeaders, status_trailers, validate_headers
from rolo.grpc.request import GrpcRequest
from rolo.grpc.status import StatusCode

from .twisted_grpc import (
    DEFAULT_CONNECTION_WINDOW_SIZE,
    DEFAULT_STREAM_WINDOW_SIZE,
    END_OF_REQUEST,
    STREAM_CLOSED,
    ErrorCodes,
    GrpcStream,
    TwistedGrpcStreamAdapter,
)
from .twisted_h2 import (
    BdpEstimator,
    ForwardedData,
    StreamReceiveWindow,
    check_window_size,
    open_connection_window,
)

LOG = logging.getLogger(__name__)

MAX_REPLAYS = 3
"""How often the proxy replays a call that the upstream refused without processing it, see ``_ForwardedCall.replay``."""

MAX_REPLAY_BYTES = 1024 * 1024
"""The most request data of a call the proxy keeps to replay the call, see ``_ForwardedCall.replay``."""


class GrpcStreamProxy:
    """
    Forwards gRPC calls to one upstream server over cleartext HTTP/2 (h2c), with a pool of connections. Example::

        proxy = GrpcStreamProxy("http://127.0.0.1:50051")

        @route("/<path:path>", methods=["GRPC"])
        def forward(request: GrpcRequest, path: str):
            proxy.forward(request)

    The request headers, including ``:authority`` and ``grpc-timeout``, reach the upstream exactly as the client sent
    them, and the upstream's response headers, data and trailers reach the client exactly as the upstream sent them.
    A stream reset on either side resets the other one. Flow control is coupled end to end: the proxy opens a
    flow-control window only once the other side took the data, and has no message size limits. When the upstream
    can't be reached, the client gets an ``UNAVAILABLE`` status; when the connection to the upstream is lost during
    a call, the client gets an ``UNAVAILABLE`` status if the upstream hadn't sent its response headers yet, and the
    stream is reset with ``CANCEL`` otherwise.

    A call the upstream refused without processing it, because its stream is above the ``last_stream_id`` of a
    GOAWAY, or because the upstream reset it with ``REFUSED_STREAM``, is safe to replay (RFC 9113, section 8.7). The
    proxy replays it on another connection, like when the upstream rotates its connections (grpc-go's
    ``MaxConnectionAge``), up to ``MAX_REPLAYS`` times, as long as it still has the request data it sent, see
    ``_ForwardedCall.replay``. Otherwise the client gets an ``UNAVAILABLE`` status after a GOAWAY, and the
    ``REFUSED_STREAM`` reset.

    A connection carries as many concurrent calls as the upstream allows with ``SETTINGS_MAX_CONCURRENT_STREAMS``,
    the proxy opens more connections as needed. The connections receive like the connections that serve gRPC, see
    ``GrpcH2Connection.streamWindowSize`` and ``connectionWindowSize``: the window of a call's response starts at
    HTTP/2's default 65,535 bytes, and grows only while the client keeps up with the response, as far as the
    connection's bandwidth-delay product needs. It grows by what the client acknowledged with WINDOW_UPDATE frames,
    since the data a client holds in its own window doesn't show that it read anything: a call whose client doesn't
    read holds no more than 65,535 bytes of the response in the proxy. Likewise, the window of a call's request grows
    only while the upstream keeps up with it, by what the upstream acknowledged.
    """

    def __init__(
        self,
        upstream: str,
        reactor=None,
        connect_timeout: float = 10,
        stream_window_size: int = DEFAULT_STREAM_WINDOW_SIZE,
        connection_window_size: int = DEFAULT_CONNECTION_WINDOW_SIZE,
    ):
        """
        :param upstream: the URL of the upstream server, like ``http://127.0.0.1:50051``
        :param reactor: the reactor, by default the global one
        :param connect_timeout: the seconds to wait for a connection to the upstream to be established
        :param stream_window_size: the size the receive window of each stream to the upstream may grow to, in
            bytes: how much of a response the upstream may send before the client took it. A call whose client stops
            reading holds up to the window its stream grew to, and one whose client doesn't read at all no more than
            65,535 bytes.
        :param connection_window_size: the receive window of each connection to the upstream in bytes, which all its
            streams share
        :raises ValueError: if the upstream isn't a cleartext HTTP URL, or a window is smaller than HTTP/2's default
            65,535 bytes, or larger than HTTP/2 allows
        """
        url = urlsplit(upstream)
        if url.scheme != "http" or not url.hostname:
            raise ValueError(f"unsupported upstream {upstream!r}, expected http://<host>:<port>")
        check_window_size("stream_window_size", stream_window_size)
        check_window_size("connection_window_size", connection_window_size)
        if reactor is None:
            from twisted.internet import reactor
        self._reactor = reactor
        self._pool = _UpstreamPool(
            url.hostname,
            url.port or 80,
            reactor,
            connect_timeout,
            streamWindowSize=stream_window_size,
            connectionWindowSize=connection_window_size,
        )

    def forward(self, request: GrpcRequest):
        """
        Hands the call over to the proxy, which forwards it to the upstream from then on, and returns right away.
        The call has to be forwarded before anything was received from, or sent to, the client. The proxy leaves the
        deadline to the client and the upstream (``enforce_deadline`` is set to ``False``), and marks the stream as
        handed off, so ``Gateway.accept_grpc`` leaves the call alone after the endpoint returns. Use
        ``request.call.add_done_callback`` to learn how the call ended: ``call.code`` and ``call.details`` are the
        upstream's status, and ``call.stream.reset_code`` is set if a stream reset ended the call.

        :param request: the gRPC request, served through ``rolo.serving.twisted``
        :raises CallCancelledError: if the call was cancelled already
        """
        adapter = request.grpc_stream
        if not isinstance(adapter, TwistedGrpcStreamAdapter):
            raise TypeError("GrpcStreamProxy can only forward calls served through twisted")
        if adapter.handed_off:
            raise ValueError("the call was handed off already")
        if adapter.received or adapter.headers_sent:
            raise ValueError("the call has to be forwarded before anything was received or sent")
        if adapter.cancelled:
            raise adapter._stream.cancelledError()
        adapter.enforce_deadline = False
        adapter.handed_off = True
        adapter._callFromThread(self._start, adapter._stream)

    def _start(self, stream: GrpcStream):
        if stream.closed or stream.ended or stream.cancelCode is not None:
            return
        _ForwardedCall(self._pool, stream).start()

    def close(self):
        """
        Closes the connections to the upstream. Calls that are still being forwarded are reset, and calls forwarded
        afterwards fail with an ``UNAVAILABLE`` status.
        """
        if self._reactor.running:
            self._reactor.callFromThread(self._pool.close)
        else:
            self._pool.close()


class _ForwardedCall:
    """
    Couples the stream of a call from the client (downstream) with a stream to the upstream, on the reactor thread.
    """

    def __init__(self, pool: "_UpstreamPool", downstream: GrpcStream):
        self.pool = pool
        self.downstream = downstream
        self.requestHeaders = list(downstream.headers)
        self.upstream: _UpstreamConnection | None = None
        self.streamID: int | None = None
        self.cancelled = False
        """Whether the client cancelled the call, or went away."""
        self._requestEnded = False
        """Whether END_STREAM was sent to the upstream."""
        self._responseEnded = False
        """Whether the upstream ended its response."""
        self._upstreamClosed = False
        """Whether nothing can be sent to the upstream anymore."""
        self._responseForwarded = False
        """Whether the end of the response (trailers, end of stream, reset or failure) is queued for the client."""
        self._toUpstream: deque = deque()
        self._toDownstream: deque = deque()
        self._writing = False
        self._writtenRightAway = False
        self._flushingDownstream = False
        self._window: StreamReceiveWindow | None = None
        """The receive window of the call's stream to the upstream."""
        self._sentUpstream = ForwardedData()
        """The request data sent on the stream to the upstream, which the upstream acknowledges."""
        self._sent: list[bytes] | None = []
        """The request data sent to the upstream, kept to replay the call, or ``None`` once it can't be replayed."""
        self._sentBytes = 0
        self._replays = 0

    def start(self):
        self.downstream.takeOver(self.downstreamReceived)
        self.downstream.onDataAcknowledged(self._downstreamAcknowledged)
        if not self.cancelled:
            self.pool.acquire(self)

    # client -> upstream

    def downstreamReceived(self, item):
        if item is STREAM_CLOSED:
            self._downstreamClosed()
            return
        if self._upstreamClosed:
            # the upstream ended the call, the rest of the request goes nowhere
            if item is not END_OF_REQUEST:
                self.downstream.dataDiscarded(item[1])
            return
        if item is END_OF_REQUEST:
            self._toUpstream.append(END_OF_REQUEST)
        else:
            data, flowControlledLength = item
            last = self._toUpstream[-1] if self._toUpstream else None
            if isinstance(last, list):
                # join the data, so the queue holds no more than the client's window, however small its frames are
                if not isinstance(last[0], bytearray):
                    last[0] = bytearray(last[0])
                last[0] += data
                last[1] += flowControlledLength
            else:
                self._toUpstream.append([data, flowControlledLength, 0, False])
        self._flushToUpstream()
        # the data the upstream didn't take right away is queued for it
        for queuedItem in self._toUpstream:
            if queuedItem is not END_OF_REQUEST:
                queuedItem[3] = True

    def _downstreamClosed(self):
        if self.downstream.cancelCode is None:
            # the proxy ended the call towards the client. if the client hadn't ended the request, the server told it
            # to stop sending, so the request to the upstream has to be ended as well
            if self.upstream is not None and not self._upstreamClosed and not self._requestEnded:
                self._upstreamClosed = True
                errorCode = ErrorCodes.NO_ERROR if self._responseEnded else ErrorCodes.CANCEL
                self.upstream.resetStream(self.streamID, errorCode)
            return
        # the client reset the stream, with an error code that is forwarded as it is, or the connection to the client
        # was lost
        self.cancelled = True
        self._toUpstream.clear()
        self._toDownstream.clear()
        if self.upstream is not None and not self._upstreamClosed:
            self._upstreamClosed = True
            errorCode = self.downstream.resetCode
            self.upstream.resetStream(
                self.streamID, ErrorCodes.CANCEL if errorCode is None else errorCode
            )

    def upstreamReady(self, connection: "_UpstreamConnection"):
        """Called by the pool with a connection that has room for the call."""
        if self.cancelled:
            return
        try:
            self.streamID = connection.openStream(self)
        except h2.exceptions.ProtocolError as e:
            LOG.warning("could not forward gRPC call to the upstream: %s", e)
            self.upstreamFailed(f"Could not forward the call to the upstream: {e}")
            return
        self.upstream = connection
        self._window = StreamReceiveWindow(connection.conn.local_settings.initial_window_size)
        self._sentUpstream = ForwardedData()
        self._flushToUpstream()

    def upstreamWindowUpdated(self):
        self._flushToUpstream()

    def upstreamWindowIncremented(self, increment: int):
        """Called for a WINDOW_UPDATE frame of the upstream for the call's stream, before ``upstreamWindowUpdated``:
        the upstream read the request data it acknowledges, so the client's window may grow by it."""
        acknowledged = self._sentUpstream.windowIncremented(increment)
        if acknowledged:
            self.downstream.forwardedDataAcknowledged(acknowledged)

    def _flushToUpstream(self):
        if self.upstream is None or self._upstreamClosed:
            return
        try:
            while self._toUpstream and self._sendToUpstream(self._toUpstream[0]):
                pass
        except h2.exceptions.StreamClosedError:
            # the upstream reset the stream, and the reset event follows. it decides what happens to the request
            # queued for the upstream: a REFUSED_STREAM reset replays it, any other one drops it
            self._upstreamClosed = True
        except h2.exceptions.ProtocolError as e:
            # the connection to the upstream is broken. this may run in the client connection's ``dataReceived``,
            # where an error would drop the whole client connection
            LOG.warning("could not forward a gRPC request to the upstream: %s", e)
            self.upstream.resetStream(self.streamID, ErrorCodes.CANCEL)
            self.upstreamFailed(f"Connection to the upstream failed: {e}")
            return
        self.upstream.flush()

    def _sendToUpstream(self, item) -> bool:
        """Sends as much of the first queued item as the upstream's window allows, returns whether to go on."""
        conn = self.upstream.conn
        if item is END_OF_REQUEST:
            self._toUpstream.popleft()
            conn.end_stream(self.streamID)
            self._requestEnded = True
            if self._responseEnded:
                self._upstreamClosed = True
                self.upstream.callFinished(self.streamID)
            return False

        data, flowControlledLength, offset, queued = item
        if offset < len(data):
            window = min(
                conn.local_flow_control_window(self.streamID), conn.max_outbound_frame_size
            )
            if window <= 0:
                return False
            end = min(len(data), offset + window)
            chunk = bytes(data[offset:end])
            conn.send_data(self.streamID, chunk)
            self._sentUpstream.sent(len(chunk))
            self._keepForReplay(chunk)
            item[2] = offset = end
        if offset == len(data):
            self._toUpstream.popleft()
            # the upstream took the data into its window, so the client may send more. the proxy keeps up with the
            # client if the upstream took the data as soon as it arrived, but the client's window grows only by what
            # the upstream acknowledged, see ``upstreamWindowIncremented``
            self.downstream.dataForwarded(flowControlledLength, waited=not queued)
        return True

    def _keepForReplay(self, data: bytes):
        if self._sent is None:
            return
        self._sentBytes += len(data)
        if self._sentBytes > MAX_REPLAY_BYTES:
            self._sent = None
        else:
            self._sent.append(data)

    def upstreamTookCall(self):
        """Called when the upstream sent anything on the call's stream, or opened its flow-control window: it
        processes the call, and won't refuse it anymore."""
        self._sent = None

    def replay(self) -> bool:
        """
        Called when the upstream refused the call without processing it. Forwards the call again, on another
        connection unless the upstream only reset the stream: the request headers, the request data sent so far, and
        the end of the request if it was sent, followed by what the client sends next. ``grpc-timeout`` goes out
        unchanged again.

        The proxy keeps the request data it sent for that, up to ``MAX_REPLAY_BYTES``, until the upstream sends
        anything on the stream or opens the stream's flow-control window. An upstream that refuses a call ignores
        its stream, while one that opened the window consumed data: if it refuses the call anyway, the call fails.

        :return: whether the call is replayed, or has to fail
        """
        if self.cancelled or self._sent is None or self._replays >= MAX_REPLAYS:
            return False
        self._replays += 1
        # the client's window was opened when the data was first sent, so the replayed data doesn't count again.
        # data the client sent meanwhile is still queued, behind the data already sent, which includes the start of
        # a partly sent item
        replayed = [[data, 0, 0, True] for data in self._sent]
        if self._requestEnded:
            replayed.append(END_OF_REQUEST)
        self._toUpstream.extendleft(reversed(replayed))
        self._sent = []
        self._sentBytes = 0
        self.upstream = None
        self.streamID = None
        self._requestEnded = False
        self._upstreamClosed = False
        self.pool.acquire(self)
        return True

    # upstream -> client

    def upstreamHeaders(self, headers: RawHeaders, trailersOnly: bool):
        if trailersOnly:
            # the end of the stream follows as its own event, but forwarding the trailers may end the call towards
            # the client (and run ``_downstreamClosed``) before that
            self._responseEnded = True
            self._responseForwarded = True
            self._toDownstream.append(("trailers", headers))
        else:
            self._toDownstream.append(("headers", headers))
        self._flushToDownstream()

    def upstreamData(self, data: bytes, flowControlledLength: int):
        # data behind other data, or behind a write that waits for the client's window, is queued for the client
        queued = self._writing or bool(self._toDownstream)
        self._toDownstream.append(("data", data, flowControlledLength, queued))
        self._flushToDownstream()

    def upstreamTrailers(self, trailers: RawHeaders):
        self._responseEnded = True
        self._responseForwarded = True
        self._toDownstream.append(("trailers", trailers))
        self._flushToDownstream()

    def upstreamEnded(self):
        self._responseEnded = True
        if self._requestEnded:
            self._upstreamClosed = True
        if not self._responseForwarded:
            # the response ended with DATA, without trailers
            self._responseForwarded = True
            self._toDownstream.append(("end",))
        self._flushToDownstream()

    def upstreamReset(self, errorCode: int):
        self._upstreamClosed = True
        self._dropRequest()
        if self._responseForwarded or self.cancelled:
            # like the NO_ERROR reset a server sends after its response, when the request hasn't ended yet
            return
        self._responseForwarded = True
        self._toDownstream.clear()
        self.downstream.reset(errorCode)

    def upstreamFailed(self, reason: str):
        """Called when the upstream can't be reached, or the connection to it was lost."""
        self._upstreamClosed = True
        self._dropRequest()
        if self._responseForwarded or self.cancelled:
            return
        self._responseForwarded = True
        self._toDownstream.clear()
        downstream = self.downstream
        if downstream.ended or downstream.closed or downstream.cancelCode is not None:
            return
        if downstream.headersSent:
            downstream.reset(ErrorCodes.CANCEL)
            return
        try:
            downstream.sendTrailers(
                status_trailers(StatusCode.UNAVAILABLE, reason, trailers_only=True)
            )
        except (ValueError, CallCancelledError):
            # a write is still pending
            downstream.reset(ErrorCodes.CANCEL)

    def _dropRequest(self):
        for item in self._toUpstream:
            if item is not END_OF_REQUEST:
                self.downstream.dataDiscarded(item[1])
        self._toUpstream.clear()

    def _flushToDownstream(self):
        if self._flushingDownstream:
            return
        self._flushingDownstream = True
        downstream = self.downstream
        try:
            while self._toDownstream and not self._writing:
                self._sendToDownstream(*self._toDownstream.popleft())
        except (CallCancelledError, h2.exceptions.ProtocolError):
            # the client went away, ``_downstreamClosed`` resets the upstream
            self._toDownstream.clear()
        except ValueError as e:
            self._toDownstream.clear()
            if not (downstream.ended or downstream.closed):
                LOG.warning("could not forward the upstream's response of a gRPC call: %s", e)
                downstream.reset(ErrorCodes.INTERNAL_ERROR)
                if self.upstream is not None and not self._upstreamClosed:
                    self._upstreamClosed = True
                    self.upstream.resetStream(self.streamID, ErrorCodes.CANCEL)
        finally:
            self._flushingDownstream = False

    def _sendToDownstream(self, kind: str, *args):
        downstream = self.downstream
        if kind == "headers":
            downstream.sendHeaders(validate_headers(args[0]))
        elif kind == "data":
            data, flowControlledLength, queued = args
            self._writing = True
            d = downstream.writeData(data)
            # fires right away if the client's window had room, while the loop in ``_flushToDownstream`` continues:
            # the client keeps up with the upstream if it took the data as soon as it arrived
            self._writtenRightAway = not queued
            d.addBoth(self._dataWritten, flowControlledLength)
            self._writtenRightAway = False
        elif kind == "trailers":
            downstream.sendTrailers(validate_headers(args[0], trailers=downstream.headersSent))
        elif kind == "end":
            downstream.endStream()

    def _dataWritten(self, result, flowControlledLength: int):
        self._writing = False
        if isinstance(result, Failure):
            # the client went away, ``_downstreamClosed`` resets the upstream
            return None
        self._acknowledgeUpstream(flowControlledLength, waited=self._writtenRightAway)
        self._flushToDownstream()
        return None

    def _downstreamAcknowledged(self, length: int):
        """The client acknowledged response data with a WINDOW_UPDATE frame, so it read it: the window of the
        upstream stream may grow by it, see ``StreamReceiveWindow.acknowledged``."""
        if self._window is not None:
            self._window.acknowledged(length)

    def _acknowledgeUpstream(self, length: int, waited: bool):
        """Opens the upstream stream's flow-control window once the client took the data into its window, and grows
        it while the client keeps up, by what it acknowledged, see ``StreamReceiveWindow.forwarded``.

        :param length: the flow-controlled length of the data
        :param waited: whether the client took the data as soon as it arrived, having taken everything before
        """
        if self.upstream is None or self._responseEnded or length <= 0:
            return
        increment = self._window.forwarded(length, waited, self.upstream.bdpEstimator.bdp)
        if not increment:
            return
        try:
            self.upstream.conn.increment_flow_control_window(increment, self.streamID)
        except (h2.exceptions.ProtocolError, KeyError):
            return
        self.upstream.flush()


class _DrainingStateMachine(h2.connection.H2ConnectionStateMachine):
    """
    An h2 connection state machine that stays open when a GOAWAY arrives. h2 closes the connection right away, and
    then refuses all frames, also those of the streams the GOAWAY lets finish, so a graceful shutdown of the upstream
    (or a connection rotation like grpc-go's ``MaxConnectionAge``) would fail every call in flight.
    """

    _transitions = {
        **h2.connection.H2ConnectionStateMachine._transitions,
        (h2.connection.ConnectionState.CLIENT_OPEN, h2.connection.ConnectionInputs.RECV_GOAWAY): (
            None,
            h2.connection.ConnectionState.CLIENT_OPEN,
        ),
    }


class _DrainingH2Connection(h2.connection.H2Connection):
    """
    An h2 client connection that lets the streams below the ``last_stream_id`` of a GOAWAY finish. The proxy opens no
    new streams on it after the GOAWAY, and closes it once the remaining streams finished.
    """

    def __init__(self, config: h2.config.H2Configuration):
        super().__init__(config=config)
        self.state_machine = _DrainingStateMachine()

    def clear_outbound_data_buffer(self) -> None:
        # h2 drops the frames not sent yet when a GOAWAY arrives, which the remaining streams still need
        pass


class _UpstreamConnection(Protocol):
    """An HTTP/2 client connection to the upstream, which carries the streams of forwarded calls."""

    def __init__(self, pool: "_UpstreamPool"):
        self.pool = pool
        self.conn = _DrainingH2Connection(
            h2.config.H2Configuration(client_side=True, header_encoding=None)
        )
        self.bdpEstimator = BdpEstimator(self.conn, pool.streamWindowSize)
        """Estimates the bandwidth-delay product, which the windows of the streams may grow to."""
        self.connectionWindowAckThreshold = pool.connectionWindowSize // 4
        """The number of received bytes after which the connection's flow-control window is opened, like
        ``GrpcH2Connection.connectionWindowAckThreshold``."""
        self.calls: dict[int, _ForwardedCall] = {}
        self.ready = False
        """Whether the upstream's SETTINGS arrived, which tell how many concurrent streams it accepts."""
        self.closed = False
        self.goingAway = False
        self._unacknowledgedConnectionBytes = 0
        self._readyTimeout = None

    def connectionMade(self):
        if self.pool.closed:
            # the proxy was closed while the connection was being established
            self.transport.loseConnection()
            return
        if ITCPTransport.providedBy(self.transport):
            self.transport.setTcpNoDelay(True)
        self.conn.initiate_connection()
        open_connection_window(self.conn, self.pool.connectionWindowSize)
        self.flush()
        self._readyTimeout = self.pool.reactor.callLater(
            self.pool.connectTimeout, self.transport.abortConnection
        )

    def flush(self):
        if self.closed:
            return
        data = self.conn.data_to_send()
        if data:
            self.transport.write(data)

    def hasCapacity(self) -> bool:
        return (
            self.ready
            and not self.closed
            and not self.goingAway
            and self.conn.open_outbound_streams < self.conn.remote_settings.max_concurrent_streams
        )

    def openStream(self, call: _ForwardedCall) -> int:
        streamID = self.conn.get_next_available_stream_id()
        self.conn.send_headers(streamID, call.requestHeaders)
        self.calls[streamID] = call
        self.flush()
        return streamID

    def resetStream(self, streamID: int, errorCode: int):
        if self.closed:
            self.calls.pop(streamID, None)
            return
        try:
            self.conn.reset_stream(streamID, errorCode)
        except h2.exceptions.ProtocolError:
            pass
        self.flush()
        self.callFinished(streamID)

    def dataReceived(self, data: bytes):
        try:
            events = self.conn.receive_data(data)
        except h2.exceptions.ProtocolError as e:
            LOG.warning("HTTP/2 protocol error on the connection to the gRPC upstream: %s", e)
            self.flush()
            self.transport.loseConnection()
            return
        # ``flush`` writes the PING it may send
        self.bdpEstimator.eventsReceived(events)
        for event in events:
            try:
                self._handleEvent(event)
            except Exception:
                LOG.exception("error handling %s from the gRPC upstream", event)
                streamID = getattr(event, "stream_id", None)
                if call := self.calls.get(streamID):
                    self.resetStream(streamID, ErrorCodes.INTERNAL_ERROR)
                    call.upstreamFailed("Internal error of the proxy")
        self.flush()

    def _handleEvent(self, event: h2.events.Event):
        if isinstance(event, h2.events.RemoteSettingsChanged):
            self._settingsChanged(event)
        elif isinstance(event, h2.events.ConnectionTerminated):
            self._goAway(event.last_stream_id)
        elif isinstance(event, h2.events.WindowUpdated):
            if event.stream_id:
                call = self.calls.get(event.stream_id)
                if call is not None:
                    call.upstreamTookCall()
                    call.upstreamWindowIncremented(event.delta)
                    call.upstreamWindowUpdated()
            else:
                for call in list(self.calls.values()):
                    call.upstreamWindowUpdated()
        else:
            if isinstance(event, h2.events.DataReceived):
                # like ``GrpcH2Connection``: the connection's window is opened as data arrives, the stream's once the
                # client took the data, so a slow client holds back its own call only
                self._acknowledgeConnectionData(event.flow_controlled_length)
            self._handleStreamEvent(event)

    def _settingsChanged(self, event: h2.events.RemoteSettingsChanged):
        if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings:
            for call in list(self.calls.values()):
                call.upstreamWindowUpdated()
        if not self.ready:
            self.ready = True
            if self._readyTimeout is not None and self._readyTimeout.active():
                self._readyTimeout.cancel()
            self.pool.connectionReady(self)
        else:
            self.pool.capacityChanged()

    def _handleStreamEvent(self, event: h2.events.Event):
        call = self.calls.get(getattr(event, "stream_id", None))
        if call is None:
            return
        if not isinstance(event, h2.events.StreamReset):
            call.upstreamTookCall()
        if isinstance(event, h2.events.ResponseReceived):
            call.upstreamHeaders(list(event.headers), trailersOnly=event.stream_ended is not None)
        elif isinstance(event, h2.events.DataReceived):
            call.upstreamData(event.data, event.flow_controlled_length)
        elif isinstance(event, h2.events.TrailersReceived):
            call.upstreamTrailers(list(event.headers))
        elif isinstance(event, h2.events.StreamEnded):
            call.upstreamEnded()
            if call._requestEnded:
                self.callFinished(event.stream_id)
        elif isinstance(event, h2.events.StreamReset):
            self.callFinished(event.stream_id)
            if event.error_code != ErrorCodes.REFUSED_STREAM or not call.replay():
                call.upstreamReset(event.error_code)

    def _acknowledgeConnectionData(self, length: int):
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
            pass

    def _goAway(self, lastStreamID: int | None):
        """The upstream closes the connection, after the streams up to ``lastStreamID`` finished. It didn't process
        the calls above, which are replayed on another connection, or fail."""
        self.goingAway = True
        refused = []
        for streamID, call in list(self.calls.items()):
            if lastStreamID is None or streamID > lastStreamID:
                self.calls.pop(streamID)
                refused.append(call)
        # out of the pool first, so the replayed calls go to another connection
        self.pool.connectionDraining(self)
        for call in refused:
            if not call.replay():
                call.upstreamFailed("The upstream refused the call")
        if not self.calls:
            self.transport.loseConnection()

    def connectionLost(self, reason: Failure = None):
        self.closed = True
        if self._readyTimeout is not None and self._readyTimeout.active():
            self._readyTimeout.cancel()
        calls = list(self.calls.values())
        self.calls.clear()
        for call in calls:
            call.upstreamFailed("Connection to the upstream lost")
        self.pool.connectionClosed(self)

    def callFinished(self, streamID: int):
        """Called when both sides of a call's stream have ended, or it was reset."""
        self.calls.pop(streamID, None)
        if self.goingAway:
            if not self.calls and not self.closed:
                self.transport.loseConnection()
        else:
            self.pool.capacityChanged()


class _UpstreamPool:
    """The connections to one upstream, and the calls waiting for room on one of them."""

    def __init__(
        self,
        host: str,
        port: int,
        reactor,
        connectTimeout: float,
        maxConnections: int = 100,
        streamWindowSize: int = DEFAULT_STREAM_WINDOW_SIZE,
        connectionWindowSize: int = DEFAULT_CONNECTION_WINDOW_SIZE,
    ):
        self.host = host
        self.port = port
        self.reactor = reactor
        self.connectTimeout = connectTimeout
        self.maxConnections = maxConnections
        self.streamWindowSize = streamWindowSize
        self.connectionWindowSize = connectionWindowSize
        self.connections: list[_UpstreamConnection] = []
        self.connecting: list[_UpstreamConnection] = []
        self.draining: list[_UpstreamConnection] = []
        """The connections the upstream sent a GOAWAY on, which take no new calls, but finish the calls in flight."""
        self.waiting: deque[_ForwardedCall] = deque()
        self.closed = False
        """Whether the proxy was closed: calls fail, and no new connections are made."""

    def acquire(self, call: _ForwardedCall):
        if self.closed:
            call.upstreamFailed("Proxy closed")
            return
        self.waiting.append(call)
        self._dispatch()

    def _dispatch(self):
        while self.waiting:
            call = self.waiting[0]
            if call.cancelled:
                self.waiting.popleft()
                continue
            connection = next((c for c in self.connections if c.hasCapacity()), None)
            if connection is None:
                if self._mayConnect():
                    self._connect()
                return
            self.waiting.popleft()
            call.upstreamReady(connection)

    def _mayConnect(self) -> bool:
        """Whether another connection would make room for waiting calls."""
        if self.connecting or len(self.connections) >= self.maxConnections:
            return False
        # a connection without calls has no room because the upstream allows no streams at the moment, a new
        # connection would get the same limit
        return all(c.calls for c in self.connections)

    def _connect(self):
        protocol = _UpstreamConnection(self)
        self.connecting.append(protocol)
        endpoint = HostnameEndpoint(self.reactor, self.host, self.port, timeout=self.connectTimeout)
        d = connectProtocol(endpoint, protocol)
        d.addErrback(self._connectFailed, protocol)

    def _connectFailed(self, failure: Failure, protocol: _UpstreamConnection):
        if protocol in self.connecting:
            self.connecting.remove(protocol)
        if self.connections:
            # the waiting calls get room once calls on the existing connections finished
            LOG.warning(
                "could not open another connection to the gRPC upstream %s:%s: %s",
                self.host,
                self.port,
                failure.getErrorMessage(),
            )
            return
        self._failWaiting(
            f"Upstream {self.host}:{self.port} unavailable: {failure.getErrorMessage()}"
        )

    def _failWaiting(self, reason: str):
        waiting, self.waiting = self.waiting, deque()
        for call in waiting:
            call.upstreamFailed(reason)

    def connectionReady(self, connection: _UpstreamConnection):
        if connection in self.connecting:
            self.connecting.remove(connection)
        if connection.conn.remote_settings.max_concurrent_streams == 0 and not self.connections:
            # the upstream accepts no calls at all
            self._failWaiting(f"Upstream {self.host}:{self.port} accepts no streams")
            connection.transport.loseConnection()
            return
        self.connections.append(connection)
        self._dispatch()

    def connectionClosed(self, connection: _UpstreamConnection):
        if connection in self.connecting:
            # lost before the upstream's SETTINGS arrived, retrying would likely fail the same way
            self.connecting.remove(connection)
            if not self.connections:
                self._failWaiting(f"Upstream {self.host}:{self.port} closed the connection")
            return
        if connection in self.draining:
            self.draining.remove(connection)
        if connection in self.connections:
            self.connections.remove(connection)
        self._dispatch()

    def connectionDraining(self, connection: _UpstreamConnection):
        """Called when the upstream sent a GOAWAY on the connection. It may come more than once."""
        if connection in self.connecting:
            # before the upstream's SETTINGS arrived, so no call was forwarded on it yet
            self.connectionClosed(connection)
            return
        if connection in self.connections:
            self.connections.remove(connection)
            # keep it, so ``close`` closes it, until it's lost
            self.draining.append(connection)
        self._dispatch()

    def capacityChanged(self):
        self._dispatch()

    def close(self):
        self.closed = True
        self._failWaiting("Proxy closed")
        for connection in [*self.connections, *self.connecting, *self.draining]:
            # a connection that is still being established has no transport yet, it closes itself once it's made
            if connection.transport is not None:
                connection.transport.loseConnection()
