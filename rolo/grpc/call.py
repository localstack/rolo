import threading
import time
import typing as t

from .adapter import GrpcStreamAdapter
from .errors import GrpcError
from .protocol import (
    DEFAULT_MAX_RECEIVE_MESSAGE_LENGTH,
    GRPC_CONTENT_TYPE,
    SUPPORTED_ENCODINGS,
    MessageDecoder,
    Metadata,
    compress,
    encode_message,
    encode_metadata,
    percent_decode,
    status_trailers,
)
from .status import StatusCode


class GrpcCall:
    """
    The message-level API of a gRPC call. Messages are bytes: serializing them (like with protobuf) is up to the
    application. Example of a bidirectional streaming echo::

        def echo(request: GrpcRequest):
            call = request.call
            for message in call:
                call.send(message)
            call.finish(StatusCode.OK)

    Use either this API or the passthrough API of ``stream`` for a call, not both.

    All methods may be called from any thread except the server's IO thread. One thread may receive while another
    one sends: the sending methods (``send_initial_metadata``, ``send``, ``finish`` and ``abort``) are serialized.
    """

    stream: GrpcStreamAdapter
    """The passthrough API of the HTTP/2 stream this call is built on."""

    initial_metadata: Metadata
    """The initial metadata to send. It is sent with the response headers, before the first message or the status,
    so handlers can add to it until then."""

    trailing_metadata: Metadata | None
    """The trailing metadata the call was finished with through ``finish``."""

    max_receive_message_length: int
    """The maximum size of a received message, before and after decompression. A larger message ends the call with
    ``RESOURCE_EXHAUSTED``."""

    def __init__(
        self,
        stream: GrpcStreamAdapter,
        max_receive_message_length: int = DEFAULT_MAX_RECEIVE_MESSAGE_LENGTH,
    ):
        self.stream = stream
        self.initial_metadata = []
        self.trailing_metadata = None
        self.max_receive_message_length = max_receive_message_length
        self._compression: str | None = None
        self._send_lock = threading.RLock()
        self._decoder: MessageDecoder | None = None
        self._eof = False

    def __iter__(self) -> t.Iterator[bytes]:
        """Iterates over the received messages until the client ends the request."""
        while (message := self.receive()) is not None:
            yield message

    @property
    def code(self) -> StatusCode | None:
        """
        The status the call ended with, as sent to the client, or ``None`` if no status was sent (yet), like when
        the call was cancelled or reset. This also works for calls that were forwarded through ``stream``.
        """
        value = self._status_header(b"grpc-status")
        if value is None:
            return None
        try:
            return StatusCode(int(value))
        except ValueError:
            return StatusCode.UNKNOWN

    @property
    def details(self) -> str | None:
        """The status message the call ended with, as sent to the client."""
        value = self._status_header(b"grpc-message")
        return None if value is None else percent_decode(value)

    def _status_header(self, name: bytes) -> bytes | None:
        for key, value in self.stream.response_trailers or ():
            if key == name:
                return value
        return None

    @property
    def done(self) -> bool:
        """Whether the call has ended, see ``GrpcStreamAdapter.done``."""
        return self.stream.done

    @property
    def cancelled(self) -> bool:
        """Whether the call ended before it was finished, see ``GrpcStreamAdapter.cancelled``."""
        return self.stream.cancelled

    @property
    def deadline(self) -> float | None:
        """The deadline as a ``time.monotonic()`` value, or ``None`` if the call has no timeout."""
        return self.stream.deadline

    def time_remaining(self) -> float | None:
        """The seconds left until the deadline (at least 0), or ``None`` if the call has no timeout."""
        deadline = self.deadline
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def add_done_callback(self, fn: t.Callable[["GrpcCall"], None]):
        """
        Registers a function that is called with this call once it has ended, for whatever reason. It runs in a
        worker thread, see ``GrpcStreamAdapter.add_done_callback``.
        """
        self.stream.add_done_callback(lambda: fn(self))

    def receive(self, timeout: float = None) -> bytes | None:
        """
        Waits for the next message from the client.

        :param timeout: the maximum number of seconds to wait
        :return: the message, or ``None`` once the client has ended the request
        :raises CallCancelledError: if the call was cancelled
        :raises GrpcError: if the received data is invalid, or a message is too large
        :raises TimeoutError: if no message arrived within the timeout
        """
        decoder = self._get_decoder()
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            message = decoder.next_message()
            if message is not None:
                return message
            if self._eof:
                return None

            remaining = None if end is None else max(0.0, end - time.monotonic())
            chunk = self.stream.receive(remaining)
            if chunk is None:
                self._eof = True
                if decoder.has_partial_message and not self.stream.done:
                    raise GrpcError(StatusCode.INTERNAL, "Request ended in the middle of a message")
                return None
            decoder.feed(chunk)

    def _get_decoder(self) -> MessageDecoder:
        if self._decoder is None:
            encoding = None
            for name, value in self.stream.headers:
                if name == b"grpc-encoding":
                    encoding = value.decode("latin-1")
            self._decoder = MessageDecoder(encoding, self.max_receive_message_length)
        return self._decoder

    def set_compression(self, encoding: str | None):
        """
        Compresses the messages sent from now on with the given ``grpc-encoding``. Must be called before the
        initial metadata is sent.

        :param encoding: ``gzip``, ``deflate``, or ``None`` / ``identity`` for no compression
        """
        if encoding not in (None, *SUPPORTED_ENCODINGS):
            raise ValueError(f"unsupported grpc-encoding {encoding!r}")
        with self._send_lock:
            if self.stream.headers_sent:
                raise ValueError("compression must be set before the initial metadata is sent")
            self._compression = None if encoding == "identity" else encoding

    def send_initial_metadata(self, metadata: Metadata = None):
        """
        Sends the response headers with the initial metadata right away, instead of with the first message.

        :param metadata: metadata to add to ``initial_metadata``
        :raises ValueError: if the initial metadata was already sent, or is invalid
        """
        with self._send_lock:
            if self.stream.headers_sent:
                raise ValueError("initial metadata already sent")
            if metadata:
                self.initial_metadata.extend(metadata)
            self._send_headers()

    def _send_headers(self):
        headers = [(b":status", b"200"), (b"content-type", GRPC_CONTENT_TYPE)]
        if self._compression:
            headers.append((b"grpc-encoding", self._compression.encode("ascii")))
        headers.extend(encode_metadata(self.initial_metadata))
        self.stream.send_headers(headers)

    def send(self, message: bytes, compress_message: bool = True):
        """
        Sends a message to the client. Blocks while the client's flow-control window is exhausted.

        :param message: the message
        :param compress_message: set to ``False`` to send this message uncompressed, if compression was set with
            ``set_compression``
        :raises CallCancelledError: if the call was cancelled
        :raises ValueError: if the call was already finished
        """
        with self._send_lock:
            if not self.stream.headers_sent:
                self._send_headers()
            if self._compression and compress_message:
                frame = encode_message(compress(message, self._compression), compressed=True)
            else:
                frame = encode_message(message)
            self.stream.send_data(frame)

    def finish(
        self,
        code: StatusCode = StatusCode.OK,
        details: str | None = None,
        trailing_metadata: Metadata | None = None,
    ):
        """
        Ends the call with the given status. If nothing was sent before, the status is the whole response
        ("Trailers-Only"), unless initial metadata was added. Does nothing if the call has already ended.

        :param code: the status code
        :param details: the status message
        :param trailing_metadata: metadata to send with the status
        :raises ValueError: if the trailing metadata is invalid
        """
        code = StatusCode(code)
        encoded_metadata = encode_metadata(trailing_metadata)
        with self._send_lock:
            if self.stream.done:
                return
            trailers_only = False
            if not self.stream.headers_sent:
                if self.initial_metadata or self._compression:
                    self._send_headers()
                else:
                    trailers_only = True
            self.trailing_metadata = trailing_metadata
            self.stream.send_trailers(
                status_trailers(code, details, encoded_metadata, trailers_only=trailers_only)
            )

    def abort(self, error_code: int = 0x8):
        """
        Resets the stream, which ends the call without a status. The client sees the call as cancelled. Does nothing
        if the call has already ended.

        :param error_code: the HTTP/2 error code, ``CANCEL`` (0x8) by default
        """
        with self._send_lock:
            self.stream.reset(error_code)
