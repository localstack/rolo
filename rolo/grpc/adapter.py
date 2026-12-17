"""Adapter API between the high-level ``rolo.grpc`` call API and an HTTP/2 server like twisted."""

import typing as t

from .protocol import RawHeaders

GrpcEnvironment: t.TypeAlias = t.Dict[str, t.Any]
"""A WSGI-like environment for a gRPC call, with a ``rolo.grpc`` key that holds the ``GrpcStreamAdapter`` of the
call. ``REQUEST_METHOD`` is ``GRPC``."""


class GrpcStreamAdapter:
    """
    The HTTP/2 stream of one gRPC call, as the server exposes it to the application. This is the passthrough level:
    headers, data and trailers go out exactly as given, without any gRPC framing, so a proxy can forward a call
    verbatim. ``rolo.grpc.GrpcCall`` builds the message-level API on top of it.

    The methods are meant to be called from the thread that handles the call, never from the server's IO thread.
    One thread may receive while another one sends. The sending methods must not be called concurrently.
    """

    enforce_deadline: bool = True
    """Whether the server ends the call when its deadline (``grpc-timeout``) expires: it sends a
    ``DEADLINE_EXCEEDED`` status to the client and wakes up the handler with a ``CallCancelledError``. Set it to
    ``False`` before the deadline expires to leave the deadline to the client and, for a proxy, to the upstream."""

    handed_off: bool = False
    """Whether the stream was handed off to a component that ends the call itself, like a proxy that keeps
    forwarding the call after the endpoint returned. ``GrpcRequest.listener`` and ``Gateway.accept_grpc`` then leave
    the call alone instead of finishing it when the handler returns."""

    @property
    def headers(self) -> RawHeaders:
        """The request headers as received, pseudo-headers included."""
        raise NotImplementedError

    @property
    def deadline(self) -> float | None:
        """The deadline of the call from its ``grpc-timeout`` header as a ``time.monotonic()`` value, or ``None``
        if the call has no timeout."""
        raise NotImplementedError

    @property
    def headers_sent(self) -> bool:
        """Whether the response headers were sent."""
        raise NotImplementedError

    @property
    def response_headers(self) -> RawHeaders | None:
        """The response headers as sent, or ``None`` if none were sent."""
        raise NotImplementedError

    @property
    def response_trailers(self) -> RawHeaders | None:
        """The trailers as sent (the whole response for a Trailers-Only response), or ``None`` if none were
        sent."""
        raise NotImplementedError

    @property
    def reset_code(self) -> int | None:
        """The error code of the ``RST_STREAM`` that ended the stream, sent by either side, or ``None``."""
        raise NotImplementedError

    @property
    def done(self) -> bool:
        """Whether the call has ended: the trailers were sent, the stream was reset by either side, the connection was
        lost, or the deadline expired. Nothing can be sent anymore."""
        raise NotImplementedError

    @property
    def cancelled(self) -> bool:
        """Whether the call ended before the handler finished it: the client reset the stream, the connection was
        lost, or the deadline expired."""
        raise NotImplementedError

    def receive(self, timeout: float = None) -> bytes | None:
        """
        Waits for the next chunk of the request body. The chunks are the data of DATA frames as received, where frames
        that arrived while no one received are joined, not gRPC messages.
        Receiving a chunk opens the flow-control window for the client to send more.

        :param timeout: the maximum number of seconds to wait
        :return: the next chunk, or ``None`` once the client has ended the request (or the handler has ended the call)
        :raises CallCancelledError: if the call was cancelled
        :raises TimeoutError: if no data arrived within the timeout
        """
        raise NotImplementedError

    def send_headers(self, headers: RawHeaders):
        """
        Sends the response headers exactly as given. They have to include the ``:status`` pseudo-header.

        :param headers: the header block
        :raises CallCancelledError: if the call was cancelled
        :raises ValueError: if the headers were already sent, the call has ended, or the header block is invalid
        """
        raise NotImplementedError

    def send_data(self, data: bytes):
        """
        Sends response data. Blocks while the client's flow-control window is exhausted.

        :param data: the data
        :raises CallCancelledError: if the call was cancelled
        :raises ValueError: if the headers were not sent yet, or the call has ended
        """
        raise NotImplementedError

    def send_trailers(self, trailers: RawHeaders):
        """
        Sends the trailers exactly as given, after all data sent before, and ends the call. If no headers were sent,
        the trailers are the whole response ("Trailers-Only"), and have to include the ``:status`` pseudo-header.
        If the client has not ended the request yet, the server then resets the stream with ``NO_ERROR``, which tells
        the client to stop sending (RFC 9113, section 8.1).

        :param trailers: the header block
        :raises CallCancelledError: if the call was cancelled
        :raises ValueError: if the call has ended, or the header block is invalid
        """
        raise NotImplementedError

    def reset(self, error_code: int = 0x8):
        """
        Resets the stream with ``RST_STREAM``, which ends the call without a status. Does nothing if the call has
        already ended.

        :param error_code: the HTTP/2 error code, ``CANCEL`` (0x8) by default
        """
        raise NotImplementedError

    def add_done_callback(self, fn: t.Callable[[], None]):
        """
        Registers a function that is called once the call has ended, for whatever reason. The function runs in a
        worker thread, never in the server's IO thread. If the call has already ended, it is called right away.

        :param fn: the function to call
        """
        raise NotImplementedError


class GrpcListener(t.Protocol):
    """
    Similar to a WSGI application, but receives a ``GrpcEnvironment`` for each gRPC call. The server calls it in a
    worker thread as soon as the request headers arrived, and the listener handles the call for its whole lifetime.
    Use ``rolo.grpc.GrpcRequest.listener`` to create one from a function that receives a ``GrpcRequest``.
    """

    def __call__(self, environ: GrpcEnvironment):
        raise NotImplementedError
