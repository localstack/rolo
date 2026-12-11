"""
Bindings to serve rolo through Twisted.
"""

import logging
import time
import typing as t
from io import BytesIO
from queue import Empty, Queue
from typing import Iterator, Sequence, Tuple, Union

from twisted.internet import reactor
from twisted.internet.interfaces import IPushProducer
from twisted.internet.protocol import Protocol
from twisted.internet.threads import blockingCallFromThread
from twisted.protocols.policies import ProtocolWrapper
from twisted.python import threadable
from twisted.python.components import proxyForInterface
from twisted.web.http import H2_ENABLED, HTTPChannel, _GenericHTTPChannelProtocol, urlparse
from twisted.web.http_headers import Headers as TwistedHeaders
from twisted.web.resource import IResource
from twisted.web.server import NOT_DONE_YET, Request, Site
from twisted.web.server import Request as TwistedRequest
from twisted.web.wsgi import WSGIResource, _WSGIResponse, _wsgiString
from werkzeug.datastructures import Headers
from wsproto import ConnectionState, ConnectionType, WSConnection, events
from zope.interface import implementer

from rolo.gateway import Gateway
from rolo.gateway.wsgi import WsgiGateway
from rolo.grpc import GrpcListener, GrpcRequest
from rolo.serving import SERVER_HEADER_PASSTHROUGH
from rolo.websocket import (
    WebSocketDisconnectedError,
    WebSocketEnvironment,
    WebSocketListener,
    WebSocketProtocolError,
    WebSocketRequest,
)
from rolo.websocket import (
    adapter as rolows,
)

if H2_ENABLED:
    from rolo.serving.twisted_grpc import GrpcH2Connection
    from rolo.serving.twisted_h2 import RoloH2Connection

if t.TYPE_CHECKING:
    from _typeshed.wsgi import WSGIEnvironment

LOG = logging.getLogger(__name__)


def to_flat_header_list(headers: TwistedHeaders) -> list[tuple[bytes, bytes]]:
    result = []
    for k, vs in headers.getAllRawHeaders():
        for v in vs:
            result.append((k, v))
    return result


def update_wsgi_environment(environ: "WSGIEnvironment", request: TwistedRequest):
    """
    Update the pre-populated WSGI environment with additional data, needed by rolo, from the webserver
    request object.

    :param environ: the environment to update
    :param request: the webserver request object
    """
    # store raw headers
    environ["rolo.headers"] = to_flat_header_list(request.requestHeaders)

    # TODO: check if twisted input streams are really properly terminated
    # this is needed for streaming requests
    environ["wsgi.input_terminated"] = True

    if not request.path.startswith(b"/"):
        # TODO: this is a bug in Twisted: when the HTTP request contains a full absolute-form URI (when a request is
        #  proxied) instead of a relative path, the `PATH_INFO` is wrong, as Twisted will use the full URI as the path.
        #  `twisted.web.wsgi` will even replace the first char with a slash, leading to something looking like
        #  '/ttp://sns.eu-central-1.amazonaws.com/'
        # See RFC7230: https://tools.ietf.org/html/rfc7230#section-5.3.2
        # > When making a request to a proxy, other than a CONNECT or server-wide OPTIONS request (as detailed below),
        # > a client MUST send the target URI in absolute-form as the request-target.... An example absolute-form
        # > of request-line would be:
        # > GET http://www.example.org/pub/WWW/TheProject.html HTTP/1.1
        #
        # we need to fix it upstream, but this is a global workaround for now
        environ["PATH_INFO"] = urlparse(request.path).path.decode("utf-8")

    # create RAW_URI and REQUEST_URI
    environ["REQUEST_URI"] = request.uri.decode("utf-8")
    environ["RAW_URI"] = request.uri.decode("utf-8")
    # client addr/port
    addr = request.getClientAddress()
    environ["REMOTE_ADDR"] = addr.host
    environ["REMOTE_PORT"] = str(addr.port)


def to_websocket_environment(request: Request) -> WebSocketEnvironment:
    """
    Creates a pseudo WSGI environment to be used for the rolo WebsocketRequest. Partially copied from twisted.web.wsgi.

    :param request: the twisted webserver request
    :return: a WSGI-like environment for rolo
    """
    if request.prepath:
        scriptName = b"/" + b"/".join(request.prepath)
    else:
        scriptName = b""

    if request.postpath:
        pathInfo = b"/" + b"/".join(request.postpath)
    else:
        pathInfo = b""

    parts = request.uri.split(b"?", 1)
    if len(parts) == 1:
        queryString = b""
    else:
        queryString = parts[1]

    environ = {
        "REQUEST_METHOD": "WEBSOCKET",
        "REMOTE_ADDR": _wsgiString(request.getClientAddress().host),
        "REMOTE_PORT": _wsgiString(str(request.getClientAddress().port)),
        "SCRIPT_NAME": _wsgiString(scriptName),
        "PATH_INFO": _wsgiString(pathInfo),
        "QUERY_STRING": _wsgiString(queryString),
        "CONTENT_TYPE": _wsgiString(request.getHeader(b"content-type") or ""),
        "CONTENT_LENGTH": _wsgiString(request.getHeader(b"content-length") or ""),
        "SERVER_NAME": _wsgiString(request.getRequestHostname()),
        "SERVER_PORT": _wsgiString(str(request.getHost().port)),
        "SERVER_PROTOCOL": _wsgiString(request.clientproto),
        "REQUEST_URI": request.uri.decode("utf-8"),
        "RAW_URI": request.uri.decode("utf-8"),
    }

    # store raw headers for rolo
    environ["rolo.headers"] = to_flat_header_list(request.requestHeaders)

    # WSGI headers
    for name, values in request.requestHeaders.getAllRawHeaders():
        name = "HTTP_" + _wsgiString(name).upper().replace("-", "_")
        environ[name] = ",".join(_wsgiString(v) for v in values).replace("\n", " ")

    environ.update(
        {
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": request.isSecure() and "https" or "http",
            "wsgi.run_once": False,
            "wsgi.multithread": True,
            "wsgi.multiprocess": False,
            "wsgi.errors": BytesIO(),
            "wsgi.input": BytesIO(),
        }
    )

    return environ


class TwistedHeaderAdapter(TwistedHeaders):
    """
    Custom twisted server Headers object to handle header casing. This was introduced to abstract away the refactoring
    that happened in https://github.com/twisted/twisted/pull/12264.
    """

    def __init__(self, *args, **kwargs):
        # initialized first, since ``Headers.__init__`` may already set headers
        self._caseMappings = {}
        super().__init__(*args, **kwargs)

    def rememberHeaderCasing(self, name: Union[str, bytes]) -> None:
        """
        Receives a raw header in its original casing and stores it to later restore the header casing in
        ``getAllRawHeaders``. If a header is remembered multiple times with different casing, the last one wins.
        """
        name = _encode_header_name(name)
        self._caseMappings[name.lower()] = name

    def getAllRawHeaders(self) -> Iterator[Tuple[bytes, Sequence[bytes]]]:
        for k, v in self._rawHeaders.items():
            yield self._caseMappings.get(k.lower(), k), v


class TwistedRequestHeaderAdapter(TwistedHeaderAdapter):
    """
    Request headers, which keep the casing of the first occurrence of a header, like AWS does when a client sends
    a header multiple times with different casing.

    They also remember the casing of names set with ``setRawHeaders``: over HTTP/2, twisted's ``H2Stream`` adds the
    request headers that way, with the names as received (lowercase), without going through
    ``HTTPChannel.headerReceived``. ``addRawHeader`` is not tracked, since ``HTTPChannel.headerReceived`` calls it
    with the canonicalized name, before ``HeaderPreservingHTTPChannel`` remembers the name as received.
    """

    def rememberHeaderCasing(self, name: Union[str, bytes]) -> None:
        name = _encode_header_name(name)
        self._caseMappings.setdefault(name.lower(), name)

    def setRawHeaders(self, name: Union[str, bytes], values: Sequence[Union[str, bytes]]) -> None:
        super().setRawHeaders(name, values)
        self.rememberHeaderCasing(name)

    def removeHeader(self, name: Union[str, bytes]) -> None:
        super().removeHeader(name)
        self._caseMappings.pop(_encode_header_name(name).lower(), None)


def _encode_header_name(name: Union[str, bytes]) -> bytes:
    return name.encode("latin-1") if isinstance(name, str) else name


class TwistedRequestAdapter(TwistedRequest):
    """
    Custom twisted server Request object to handle header casing.
    """

    requestHeaders: TwistedRequestHeaderAdapter
    responseHeaders: TwistedHeaderAdapter

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requestHeaders = TwistedRequestHeaderAdapter()
        self.responseHeaders = TwistedHeaderAdapter()


H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
"""The connection preface every HTTP/2 client sends first (RFC 9113, section 3.4)."""


class PriorKnowledgeHTTPChannelProtocol(_GenericHTTPChannelProtocol):
    """
    A ``_GenericHTTPChannelProtocol`` that also switches to HTTP/2 when the client starts the connection with the
    HTTP/2 preface without having negotiated ``h2`` via ALPN. Twisted only switches when ALPN negotiated ``h2``,
    and otherwise passes the preface to the HTTP/1 channel, which responds with a ``400 Bad Request``.

    Clients do this over cleartext TCP ("prior knowledge"), but some also do it over TLS without sending ALPN at
    all, like the AWS SDK for Java v2 Netty client with its default ``ProtocolNegotiation.ASSUME_PROTOCOL``. AWS
    accepts such connections.

    Both ways to HTTP/2, prior knowledge and ALPN, go through ``_switchToH2``, which builds the HTTP/2 connection with
    the factory's ``buildH2Connection`` (see ``TwistedGateway.buildH2Connection``), or a ``RoloH2Connection`` if the
    factory has none, instead of twisted's ``H2Connection``.
    """

    _prefaceBuffer = b""

    def dataReceived(self, data):
        if self._negotiatedProtocol is not None:
            return self._channel.dataReceived(data)

        negotiatedProtocol = getattr(self._channel.transport, "negotiatedProtocol", None)
        if negotiatedProtocol == b"h2":
            # negotiated via ALPN (or by a wrapping transport). twisted would switch to its own ``H2Connection``
            self._switchToH2()
            return self._channel.dataReceived(data)
        if negotiatedProtocol is not None:
            return super().dataReceived(data)

        # the preface may arrive in fragments, so we buffer until we can tell whether this is the preface
        data = self._prefaceBuffer + data
        if len(data) < len(H2_PREFACE) and H2_PREFACE.startswith(data):
            self._prefaceBuffer = data
            return
        self._prefaceBuffer = b""

        if data.startswith(H2_PREFACE):
            self._switchToH2()
        else:
            self._negotiatedProtocol = b"http/1.1"

        return self._channel.dataReceived(data)

    def _switchToH2(self):
        """
        Replaces the HTTP/1 channel with the HTTP/2 connection ``_buildH2Connection`` builds, the same way
        ``_GenericHTTPChannelProtocol.dataReceived`` does with twisted's ``H2Connection`` when ALPN negotiated ``h2``.
        """
        if not H2_ENABLED:
            raise ValueError("Received HTTP/2 connection preface without HTTP/2 support.")

        # unregister the HTTPChannel from the transport so that the H2Connection can register itself
        networkProducer = self._channel._networkProducer
        networkProducer.unregisterProducer()

        # cancel the old channel's timeout
        self._channel.setTimeout(None)

        transport = self._channel.transport
        self._channel = self._buildH2Connection()
        self._channel.requestFactory = self._requestFactory
        self._channel.site = self._site
        self._channel.factory = self._factory
        self._channel.timeOut = self._timeOut
        self._channel.callLater = self._callLater
        self._channel.makeConnection(transport)

        # register the H2Connection as the transport's producer, so that the transport can apply back pressure
        networkProducer.registerProducer(self._channel, True)

        self._negotiatedProtocol = b"h2"

    def _buildH2Connection(self) -> "RoloH2Connection":
        build = getattr(self._factory, "buildH2Connection", None)
        if build is not None:
            return build()
        return RoloH2Connection()


class HeaderPreservingHTTPChannel(HTTPChannel):
    """
    Special HTTPChannel implementation that uses ``Headers._caseMappings`` to retain header casing both for
    request headers (server -> WSGI), and response headers (WSGI -> client).
    """

    requestFactory = TwistedRequestAdapter

    @staticmethod
    def protocol_factory():
        return PriorKnowledgeHTTPChannelProtocol(HeaderPreservingHTTPChannel())

    def headerReceived(self, line):
        if not super().headerReceived(line):
            return False
        # remember casing of headers for requests, note that this will only work if TwistedRequestAdapter is used
        # as the Request object type, which requires a correct setup of the `Site` object.
        header, data = line.split(b":", 1)
        request: TwistedRequestAdapter = self.requests[-1]
        request.requestHeaders.rememberHeaderCasing(header)
        return True

    def writeHeaders(
        self, version: bytes, code: bytes, reason: bytes, headers: list | TwistedHeaders
    ):
        """Alternative implementation that writes the raw headers instead of sanitized versions."""
        responseLine = version + b" " + code + b" " + reason + b"\r\n"
        headerSequence = [responseLine]

        if isinstance(headers, list):
            # older twisted versions sometime before 24.10 passed a list to this method
            for name, value in headers:
                line = name + b": " + value + b"\r\n"
                headerSequence.append(line)
        else:
            # newer twisted versions instead pass the headers object
            for name, values in headers.getAllRawHeaders():
                for value in values:
                    line = name + b": " + value + b"\r\n"
                    headerSequence.append(line)

        headerSequence.append(b"\r\n")
        self.transport.writeSequence(headerSequence)

    def isSecure(self):
        # used to determine the WSGI url scheme (http vs https)
        try:
            # ``self.transport`` will be a ``TLSMultiplexer`` instance in our case
            return self.transport.isSecure()
        except AttributeError:
            return super().isSecure()


class HeaderPreservingWSGIResponse(_WSGIResponse):
    def __init__(self, reactor, threadpool, application, request):
        super().__init__(reactor, threadpool, application, request)
        update_wsgi_environment(self.environ, request)

    def startResponse(self, *args, **kwargs):
        result = super().startResponse(*args, **kwargs)
        # before starting the WSGI response, make sure we store the raw case mappings into the response
        # headers
        for header, _ in self.headers:
            header = header.encode("latin-1")
            self.request.responseHeaders.rememberHeaderCasing(header)
        return result

    def _sendResponseHeaders(self):
        super()._sendResponseHeaders()
        # twisted drops the ``Server`` header set by the application, and ``Request.process`` already set its own.
        # the application can opt in to sending exactly its own ``Server`` header(s), or none at all. this runs in
        # the reactor thread once the response started, and sees the environ key the same way it sees
        # ``self.status`` and ``self.headers``: set by the application thread before it handed over to the reactor.
        if not self.environ.get(SERVER_HEADER_PASSTHROUGH):
            return
        values = [
            value.encode("latin-1") for name, value in self.headers if name.lower() == "server"
        ]
        if values:
            # ``startResponse`` remembered the casing the application used for the header name
            self.request.responseHeaders.setRawHeaders(b"Server", values)
        else:
            self.request.responseHeaders.removeHeader(b"Server")


class HeaderPreservingWSGIResource(WSGIResource):
    def render(self, request):
        response = HeaderPreservingWSGIResponse(
            self._reactor, self._threadpool, self._application, request
        )
        response.start()
        return NOT_DONE_YET


@implementer(IResource)
class WebsocketResourceDecorator(proxyForInterface(IResource)):
    """
    Wrapper around a ``WSGIResource`` that intercepts websocket requests, and calls the
    ``WebSocketListener`` in a separate thread, similar to how ``WSGIResource`` dispatches its requests.
    """

    original: WSGIResource
    isLeaf = True

    def __init__(
        self,
        original: WSGIResource,
        websocketListener: WebSocketListener,
    ):
        super().__init__(original)
        self.websocketListener = websocketListener

    def render(self, request: Request):
        if upgrade := request.getHeader("upgrade"):
            if upgrade.lower() == "websocket":
                self._processWebsocket(request)
                return NOT_DONE_YET

        return super().render(request)

    def _processWebsocket(self, request: Request):
        channel = WebSocketChannel(request, self.original._reactor)
        # lets the channel know when the transport's send buffer is full
        request.registerProducer(channel, True)
        if isinstance(request.channel.transport, ProtocolWrapper):
            request.transport.wrappedProtocol = channel
        else:
            request.transport.protocol = channel

        channel.initiateUpgrade()

        environment = to_websocket_environment(request)
        environment["rolo.websocket"] = TwistedWebSocketAdapter(channel, self.original._reactor)
        # WSGIResource also dispatches requests through the threadpool
        self.original._threadpool.callInThread(self.websocketListener, environment)


@implementer(IPushProducer)
class WebSocketChannel(Protocol):
    """
    Websocket protocol implementation over twisted. Note this is a ``twisted.internet.Protocol``, not a
    Python Protocol class.
    """

    eventQueue: Queue[events.Event]

    closeTimeout: float = 5
    """Seconds to wait for the client's close frame after the server sent its own, before terminating the TCP
    connection anyway. The timeout starts once the transport's send buffer is no longer full, so a slow client
    has the time to read the messages sent before the close frame."""

    closeAbortTimeout: float = 30
    """Seconds after the server sent its close frame, after which the TCP connection is aborted if it is still
    open, discarding any data still buffered. This bounds the close of a client that stopped reading."""

    def __init__(self, request: Request, reactor=reactor):
        self.request = request
        self.reactor = reactor
        self.wsproto = WSConnection(ConnectionType.SERVER)
        self.eventQueue = Queue()
        self.upgraded = False
        self._closeTimeoutCall = None
        self._closeAbortCall = None
        self._transportPaused = False
        self._closeTimeoutPending = False
        self._messageParts: list[str | bytes] = []
        self.lastReceivedAt = time.monotonic()

    @property
    def closed(self):
        return self.request.finished

    def initiateUpgrade(self):
        headers = [(k, v) for k, vs in self.request.requestHeaders.getAllRawHeaders() for v in vs]
        self.wsproto.initiate_upgrade_connection(headers, self.request.path)

        for event in self.wsproto.events():
            self.eventQueue.put(event)
            if isinstance(event, events.CloseConnection):
                self.close()

    def connectionLost(self, reason):
        if self._closeAbortCall and self._closeAbortCall.active():
            self._closeAbortCall.cancel()
        self.close()

    def dataReceived(self, data: bytes) -> None:
        self.lastReceivedAt = time.monotonic()
        self.wsproto.receive_data(data)
        for event in self.wsproto.events():
            if isinstance(event, events.Ping):
                self.wsSend(events.Pong(event.payload))
                continue
            if self.wsproto.state == ConnectionState.LOCAL_CLOSING:
                # the server closed the websocket already, the listener doesn't consume any more frames
                continue
            if isinstance(event, events.Message):
                # wsproto emits the data of a message as it arrives, frame by frame and in chunks of a
                # frame, while the listener receives complete messages
                self._messageParts.append(event.data)
                if not event.message_finished:
                    continue
                data = event.data[:0].join(self._messageParts)
                self._messageParts = []
                event = type(event)(data=data)
            # TODO: filter other event types that are not expected by WebSocketAdapter
            # queue the event before ``close()`` queues its poison pill, so the consumer sees the
            # client's close code and reason
            self.eventQueue.put_nowait(event)
            if isinstance(event, events.CloseConnection):
                # complete the closing handshake (RFC 6455 section 7): echo the close frame,
                # then terminate the TCP connection, which is the server's job
                self.wsSend(event.response())
                self.close()

    def wsSend(self, event: events.Event):
        request = self.request
        if request.finished:
            return
        if self.wsproto.state in (ConnectionState.LOCAL_CLOSING, ConnectionState.CLOSED):
            return
        data = self.wsproto.send(event)
        if isinstance(event, events.AcceptConnection):
            self.upgraded = True
        request.transport.write(data)

    def wsReject(
        self,
        statusCode: int,
        extraHeaders: Headers,
        body: t.Iterator[bytes] | None = None,
    ):
        # this sends an HTTP response back to the client before the request was upgraded. we could also use
        # ``self.wsSend(events.RejectConnection(statusCode, ...))`` which would write the HTTP response
        # generated by wsproto to the transport, but instead we re-use twisted's request/response mechanism
        # which is cleaner here, though perhaps inconsistent with the rest of the implementation.
        # TODO: set default twisted headers
        request = self.request
        if request.finished:
            return

        request.setResponseCode(statusCode)
        for k, v in extraHeaders.to_wsgi_list():
            request.responseHeaders.addRawHeader(k, v)

        if body:
            for b in body:
                request.write(b)

        self.close()

    def wsClose(self, code: int = 1000, reason: t.Optional[str] = None):
        if self.request.finished or self.wsproto.state == ConnectionState.LOCAL_CLOSING:
            return
        if self.wsproto.state != ConnectionState.OPEN:
            self.close()
            return
        try:
            self.wsSend(events.CloseConnection(code, reason))
        except BaseException:
            self.close()
            raise
        # the server terminates the TCP connection once it has both sent and received a close frame (RFC 6455
        # section 5.5.1), so ``dataReceived`` terminates it when the client echoes the close frame. terminating it
        # right away would stop reading the client's frames, and closing a socket with unread data makes the kernel
        # reset the connection, which discards the frames the client has not read yet (RFC 6455 section 1.4).
        # a client that doesn't echo the close frame gets the TCP connection terminated after ``closeTimeout``.
        if self._transportPaused:
            self._closeTimeoutPending = True
        else:
            self._startCloseTimeout()
        self._closeAbortCall = self.reactor.callLater(self.closeAbortTimeout, self._abort)
        # special internal poison pill, the websocket is closed for the listener already
        self.eventQueue.put_nowait(events.CloseConnection(None))

    def _abort(self):
        self.close()
        self.request.transport.abortConnection()

    def _startCloseTimeout(self):
        self._closeTimeoutPending = False
        self._closeTimeoutCall = self.reactor.callLater(self.closeTimeout, self.close)

    def pauseProducing(self):
        self._transportPaused = True

    def resumeProducing(self):
        self._transportPaused = False
        if self._closeTimeoutPending:
            self._startCloseTimeout()

    def stopProducing(self):
        pass

    def close(self):
        self._closeTimeoutPending = False
        if self._closeTimeoutCall and self._closeTimeoutCall.active():
            self._closeTimeoutCall.cancel()
        if self.request.finished:
            return
        if getattr(self.request, "producer", None) is self:
            self.request.unregisterProducer()
        if self.upgraded:
            # the 101 upgrade response was written raw to the transport, so ``Request.finish()``
            # must not write its own (never started) HTTP response into the websocket stream
            self.request.startedWriting = 1
        # the HTTP channel is registered as producer of its transport, and a TLS transport defers its shutdown until
        # no producer is registered. ``HTTPChannel.loseConnection`` unregisters it first, and ``finish`` detaches
        # the channel from the request.
        channel = self.request.channel
        self.request.finish()
        channel.loseConnection()
        # special internal poison pill
        self.eventQueue.put_nowait(events.CloseConnection(None))


class TwistedWebSocketAdapter(rolows.WebSocketAdapter):
    """
    Adapter between the ``WebSocketChannel``, which lives in the reactor thread, and the ``WebSocketListener``,
    which runs in a threadpool thread. Twisted is not thread-safe, so every operation that touches the channel's
    connection state or transport is scheduled onto the reactor thread. Writing from the listener thread directly
    races with the reactor writing to the same transport, which loses or reorders data, and on TLS connections also
    with the reactor processing incoming TLS records, which breaks the connection. ``send`` is scheduled without
    waiting for the write (the reactor runs scheduled calls in order), the other operations wait for their
    completion.
    """

    channel: WebSocketChannel

    def __init__(self, channel: WebSocketChannel, reactor=reactor):
        self.channel = channel
        self.reactor = reactor

    def _mustScheduleInReactor(self) -> bool:
        # without a running reactor, there's no reactor thread to race with
        return self.reactor.running and not threadable.isInIOThread()

    def _callInReactor(self, f: t.Callable, *args):
        if self._mustScheduleInReactor():
            return blockingCallFromThread(self.reactor, f, *args)
        return f(*args)

    def _sendInReactor(self, event: events.Event):
        if self._mustScheduleInReactor():
            self.reactor.callFromThread(self.channel.wsSend, event)
        else:
            self.channel.wsSend(event)

    def receive(self, timeout: float = None) -> rolows.CreateConnection | rolows.Message:
        try:
            event = self.channel.eventQueue.get(timeout=timeout)
        except Empty as e:
            raise TimeoutError(
                f"Timeout error while reading events from websocket after {timeout}s"
            ) from e

        if isinstance(event, events.Request):
            return rolows.CreateConnection()
        if isinstance(event, events.BytesMessage):
            return rolows.BytesMessage(event.data)
        elif isinstance(event, events.TextMessage):
            return rolows.TextMessage(event.data)
        elif isinstance(event, events.CloseConnection):
            raise WebSocketDisconnectedError(event.code, event.reason)
        else:
            raise WebSocketProtocolError(f"Unexpected event type {event.__class__.__name__}")

    def send(self, event: rolows.Message, timeout: float = None):
        if isinstance(event, rolows.TextMessage):
            self._sendInReactor(events.TextMessage(event.data))
        elif isinstance(event, rolows.BytesMessage):
            self._sendInReactor(events.BytesMessage(event.data))
        else:
            raise TypeError(f"Unexpected event type {event.__class__.__name__}")

    @property
    def last_received_at(self) -> float:
        return self.channel.lastReceivedAt

    def reject(
        self,
        status_code: int,
        headers: Headers = None,
        body: t.Iterable[bytes] = None,
        timeout: float = None,
    ):
        # consume the body here, so the reactor thread doesn't run arbitrary (possibly blocking) iterators
        self._callInReactor(
            self.channel.wsReject, status_code, headers, list(body) if body else None
        )

    def accept(
        self,
        subprotocol: str = None,
        extensions: list[str] = None,
        extra_headers: Headers = None,
        timeout: float = None,
    ):
        if extra_headers:
            raw_headers = [
                (k.encode("latin-1"), v.encode("latin-1")) for k, v in extra_headers.to_wsgi_list()
            ]
        else:
            raw_headers = []

        # TODO: extensions
        event = events.AcceptConnection(subprotocol, extensions=[], extra_headers=raw_headers)
        self._callInReactor(self.channel.wsSend, event)

    def close(self, code: int = 1001, reason: str = None, timeout: float = None):
        self._callInReactor(self._close, code, reason)

    def _close(self, code: int, reason: str | None):
        if not self.channel.closed:
            self.channel.wsClose(code, reason)


class GatewayResource(proxyForInterface(IResource)):
    """
    Compound ``Resource`` implementation to serve a Gateway through a ``Site``.
    """

    def __init__(self, gateway: Gateway, reactor, threadpool):
        self.gateway = gateway
        super().__init__(
            WebsocketResourceDecorator(
                original=HeaderPreservingWSGIResource(reactor, threadpool, WsgiGateway(gateway)),
                websocketListener=WebSocketRequest.listener(gateway.accept),
            )
        )


class TwistedGateway(Site):
    """
    Expose a Gateway as a ``twisted.web.server.Site`` which is a ProtocolFactory that can be served via
    ``reactor.listenTCP``.

    With ``grpc=True``, the gateway also serves gRPC calls over HTTP/2: they reach the gateway as
    ``rolo.grpc.GrpcRequest`` through ``Gateway.accept_grpc``, while all other requests on the same connection are
    served through WSGI as before. Without it, gRPC calls are served like any other HTTP request.
    """

    grpcListener: GrpcListener | None
    """The listener that handles gRPC calls, or ``None`` if gRPC serving is disabled."""

    resetTokenBurst: int | None = None
    """The number of stream resets a client may send in a burst on an HTTP/2 connection that serves gRPC, before
    twisted's Rapid Reset protection (CVE-2023-44487) drops the connection. gRPC clients reset a stream for every
    call they cancel and every deadline they enforce themselves. ``None`` keeps twisted's default.

    twisted has this protection from 26.10 on. Older versions don't limit stream resets at all, and ignore this, see
    ``rolo.serving.twisted_grpc.RESET_LIMITS_SUPPORTED``."""

    resetTokenRate: float | None = None
    """The number of stream resets per second a client may send in the long run on an HTTP/2 connection that serves
    gRPC, see ``resetTokenBurst``, which also says which twisted versions honor it. ``None`` keeps twisted's
    default."""

    streamWindowSize: int | None = None
    """The size the receive window of each gRPC call on an HTTP/2 connection that serves gRPC may grow to, in bytes:
    how much a client may send on a call before the handler consumed it. A call's window starts at HTTP/2's default
    65,535 bytes, and grows only while its handler keeps up, as far as the round trip needs. Larger windows make
    uploads faster, since an upload gets at most about one window per round trip, but a handler that read and then
    stops holds up to the window its call grew to, for each of the up to 100 concurrent calls of a connection.
    Between 65,535 (no growth) and 2,147,483,647. ``None`` keeps the default of 1 MiB, see
    ``rolo.serving.twisted_grpc.GrpcH2Connection.streamWindowSize``."""

    connectionWindowSize: int | None = None
    """The receive window of an HTTP/2 connection that serves gRPC, in bytes, which all calls on the connection share:
    their uploads together get at most about one window per round trip. Between 65,535 (HTTP/2's default) and
    2,147,483,647. ``None`` keeps the default of 4 MiB, see
    ``rolo.serving.twisted_grpc.GrpcH2Connection.connectionWindowSize``."""

    def __init__(self, gateway: Gateway, grpc: bool = False):
        """
        :param gateway: the gateway to serve
        :param grpc: whether to serve gRPC calls natively, which requires twisted's HTTP/2 support
        """
        super().__init__(
            resource=GatewayResource(gateway, reactor, reactor.getThreadPool()),
            requestFactory=TwistedRequestAdapter,
        )
        self.protocol = HeaderPreservingHTTPChannel.protocol_factory
        if grpc and not H2_ENABLED:
            raise ValueError("serving gRPC requires twisted's HTTP/2 support (twisted[http2])")
        self.grpcListener = GrpcRequest.listener(gateway.accept_grpc) if grpc else None

    def buildH2Connection(self) -> "RoloH2Connection":
        """
        Builds the HTTP/2 connection for a connection that switched to HTTP/2, see
        ``PriorKnowledgeHTTPChannelProtocol``.

        :return: a ``GrpcH2Connection`` if gRPC serving is enabled, otherwise a ``RoloH2Connection``
        :raises ValueError: if ``streamWindowSize`` or ``connectionWindowSize`` is out of range
        """
        if self.grpcListener is None:
            return RoloH2Connection()
        return GrpcH2Connection(
            grpcListener=self.grpcListener,
            threadpool=reactor.getThreadPool(),
            resetTokenBurst=self.resetTokenBurst,
            resetTokenRate=self.resetTokenRate,
            streamWindowSize=self.streamWindowSize,
            connectionWindowSize=self.connectionWindowSize,
        )
