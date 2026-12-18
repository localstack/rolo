"""
Sans-IO helpers for the gRPC over HTTP/2 wire format, see
https://github.com/grpc/grpc/blob/master/doc/PROTOCOL-HTTP2.md. Messages are opaque bytes: serialization (like
protobuf) is up to the application.
"""

import base64
import re
import struct
import typing as t
import zlib

from .errors import GrpcError
from .status import StatusCode

Metadata: t.TypeAlias = list[tuple[str, t.Union[str, bytes]]]
"""gRPC metadata as a list of ``(key, value)`` pairs, in order and with repeated keys. Keys are lowercase. Values of
keys ending in ``-bin`` are ``bytes`` (rolo encodes and decodes their base64 representation on the wire), all
other values are ``str``."""

RawHeaders: t.TypeAlias = list[tuple[bytes, bytes]]
"""An HTTP/2 header block as a list of ``(name, value)`` pairs, pseudo-headers included."""

GRPC_METHOD = "GRPC"
"""The artificial request method of gRPC calls. On the wire a gRPC call is a ``POST``, rolo hands it to the
application with this method instead, so routes opt in to gRPC calls with ``methods=[GRPC_METHOD]``."""

GRPC_CONTENT_TYPE = b"application/grpc"

MESSAGE_HEADER = struct.Struct(">BI")
"""Each message is prefixed with a compressed flag (1 byte) and the message length (4 bytes, big endian)."""

DEFAULT_MAX_RECEIVE_MESSAGE_LENGTH = 4 * 1024 * 1024
"""The default limit of the size of received messages, the same as gRPC's."""

SUPPORTED_ENCODINGS = ("identity", "gzip", "deflate")

_TIMEOUT_UNITS = {
    "H": 3600.0,
    "M": 60.0,
    "S": 1.0,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
}
_TIMEOUT_PATTERN = re.compile(r"^(\d{1,8})([HMSmun])$")

_METADATA_KEY_PATTERN = re.compile(r"^[0-9a-z_.\-]+$")

RESERVED_METADATA_KEYS = frozenset(
    {
        "content-type",
        "te",
        "grpc-status",
        "grpc-message",
        "grpc-encoding",
        "grpc-accept-encoding",
        "grpc-timeout",
    }
)
"""Keys that rolo, or HTTP/2, sets itself: they are not part of the request metadata, and the application cannot
send them as metadata."""

_CONNECTION_SPECIFIC_HEADERS = frozenset(
    {b"connection", b"proxy-connection", b"keep-alive", b"transfer-encoding", b"upgrade"}
)


def is_grpc_content_type(content_type: bytes | str | None) -> bool:
    """
    Returns whether the given content type is a gRPC one: ``application/grpc``, optionally followed by a message
    format (``application/grpc+proto``) or parameters. gRPC-Web (``application/grpc-web``) is not gRPC.
    """
    if not content_type:
        return False
    if isinstance(content_type, str):
        content_type = content_type.encode("latin-1")
    content_type = content_type.strip().lower()
    if not content_type.startswith(GRPC_CONTENT_TYPE):
        return False
    rest = content_type[len(GRPC_CONTENT_TYPE) :]
    return not rest or rest[:1] in (b"+", b";")


def is_grpc_request(headers: t.Iterable[tuple[bytes, bytes]]) -> bool:
    """
    Returns whether an HTTP/2 request is a gRPC call: a ``POST`` with a gRPC content type.

    :param headers: the HTTP/2 request headers, pseudo-headers included, as bytes
    """
    method = None
    content_type = None
    for name, value in headers:
        if name == b":method":
            method = value
        elif name == b"content-type":
            content_type = value
    return method == b"POST" and is_grpc_content_type(content_type)


def parse_timeout(value: bytes | str) -> float:
    """
    Parses the value of a ``grpc-timeout`` header, like ``100m`` or ``5S``.

    :param value: the header value
    :return: the timeout in seconds
    :raises ValueError: if the value is malformed
    """
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    match = _TIMEOUT_PATTERN.match(value.strip())
    if not match:
        raise ValueError(f"invalid grpc-timeout {value!r}")
    amount, unit = match.groups()
    return int(amount) * _TIMEOUT_UNITS[unit]


def format_timeout(seconds: float) -> str:
    """
    Formats a timeout as the value of a ``grpc-timeout`` header, with the finest unit that fits into the 8 digits
    the header allows.

    :param seconds: the timeout in seconds
    :return: the header value
    """
    seconds = max(seconds, 0.0)
    for unit in ("n", "u", "m", "S", "M", "H"):
        amount = int(seconds / _TIMEOUT_UNITS[unit])
        if amount < 100_000_000:
            return f"{amount}{unit}"
    return "99999999H"


def percent_encode(message: str) -> bytes:
    """
    Encodes the value of a ``grpc-message`` trailer: UTF-8, with ``%`` and all bytes outside the printable ASCII range
    percent-encoded.
    """
    encoded = bytearray()
    for byte in message.encode("utf-8"):
        if 0x20 <= byte <= 0x7E and byte != 0x25:
            encoded.append(byte)
        else:
            encoded.extend(b"%%%02X" % byte)
    return bytes(encoded)


def percent_decode(value: bytes | str) -> str:
    """Decodes the value of a ``grpc-message`` trailer. Malformed escapes are kept as they are."""
    if isinstance(value, str):
        value = value.encode("latin-1")
    decoded = bytearray()
    i = 0
    while i < len(value):
        if value[i] == 0x25 and _is_hex(value[i + 1 : i + 3]):
            decoded.append(int(value[i + 1 : i + 3], 16))
            i += 3
        else:
            decoded.append(value[i])
            i += 1
    return decoded.decode("utf-8", errors="replace")


def _is_hex(value: bytes) -> bool:
    return len(value) == 2 and all(c in b"0123456789abcdefABCDEF" for c in value)


def decode_metadata(headers: t.Iterable[tuple[bytes, bytes]]) -> Metadata:
    """
    Extracts the gRPC metadata from HTTP/2 headers. Pseudo-headers and reserved headers (see
    ``RESERVED_METADATA_KEYS``) are skipped, and the base64 values of ``-bin`` keys are decoded.

    :param headers: the HTTP/2 headers as bytes
    :return: the metadata
    """
    metadata = []
    for name, value in headers:
        if name.startswith(b":"):
            continue
        key = name.decode("latin-1").lower()
        if key in RESERVED_METADATA_KEYS:
            continue
        if key.endswith("-bin"):
            # several values of a binary header may be joined with commas
            for part in value.split(b","):
                metadata.append((key, _b64decode(part.strip())))
        else:
            metadata.append((key, value.decode("latin-1")))
    return metadata


def _b64decode(value: bytes) -> bytes:
    # senders should omit the padding, but receivers must accept both
    value = value.rstrip(b"=")
    return base64.b64decode(value + b"=" * (-len(value) % 4))


def encode_metadata(metadata: Metadata | None) -> RawHeaders:
    """
    Encodes gRPC metadata into HTTP/2 headers.

    :param metadata: the metadata, see ``Metadata``
    :return: the headers as bytes
    :raises ValueError: if a key is invalid or reserved, or a value cannot be sent
    """
    headers = []
    for key, value in metadata or ():
        key = key.lower()
        if not _METADATA_KEY_PATTERN.match(key):
            raise ValueError(f"invalid metadata key {key!r}")
        if key in RESERVED_METADATA_KEYS:
            raise ValueError(f"metadata key {key!r} is reserved")
        if key.endswith("-bin"):
            if isinstance(value, str):
                value = value.encode("utf-8")
            encoded = base64.b64encode(value).rstrip(b"=")
        else:
            if isinstance(value, bytes):
                value = value.decode("latin-1")
            if not all(0x20 <= ord(c) <= 0x7E for c in value):
                raise ValueError(
                    f"value of metadata key {key!r} must be printable ASCII, use a '-bin' key for binary values"
                )
            encoded = value.encode("ascii")
        headers.append((key.encode("ascii"), encoded))
    return headers


def status_trailers(
    code: StatusCode,
    details: str | None = None,
    trailing_metadata: RawHeaders | None = None,
    trailers_only: bool = False,
) -> RawHeaders:
    """
    Creates the trailers that end a gRPC call with the given status.

    :param code: the status code
    :param details: the status message, sent as ``grpc-message``
    :param trailing_metadata: already encoded trailing metadata
    :param trailers_only: whether the response headers have not been sent. The trailers then make up the whole
        response ("Trailers-Only"), and also carry the ``:status`` and ``content-type`` headers.
    :return: the trailers
    """
    trailers = []
    if trailers_only:
        trailers.append((b":status", b"200"))
        trailers.append((b"content-type", GRPC_CONTENT_TYPE))
    trailers.append((b"grpc-status", str(int(code)).encode("ascii")))
    if details:
        trailers.append((b"grpc-message", percent_encode(details)))
    if trailing_metadata:
        trailers.extend(trailing_metadata)
    return trailers


def validate_headers(
    headers: t.Iterable[tuple[bytes, bytes]], trailers: bool = False
) -> RawHeaders:
    """
    Checks an outgoing HTTP/2 response header block before it is handed to the HTTP/2 implementation, with the rules
    of RFC 9113 that ``h2`` enforces. ``h2`` checks some of them only after it encoded the block, which updates the
    HPACK state of the whole connection, so an invalid block has to be rejected beforehand.

    :param headers: the header block, names and values as ``bytes`` or ``str``
    :param trailers: whether the block is sent after the response headers, where pseudo-headers are not allowed.
        Otherwise, the block are response headers, or a Trailers-Only response, which need a ``:status``.
    :return: the header block as a list of bytes tuples
    :raises ValueError: if the header block is invalid
    """
    result = []
    regular_seen = False
    status_seen = False
    for name, value in headers:
        name, value = _validate_header(name, value)
        if name.startswith(b":"):
            if trailers:
                raise ValueError(f"pseudo-header {name!r} is not allowed in trailers")
            if name != b":status":
                raise ValueError(f"pseudo-header {name!r} is not allowed in a response")
            if status_seen:
                raise ValueError("duplicate pseudo-header ':status'")
            if regular_seen:
                raise ValueError(f"pseudo-header {name!r} after regular headers")
            if len(value) != 3 or not value.isdigit():
                raise ValueError(f"invalid ':status' {value!r}")
            status_seen = True
        else:
            regular_seen = True
        result.append((name, value))
    if not trailers and not status_seen:
        raise ValueError("response headers need a ':status' pseudo-header")
    return result


def _validate_header(name: bytes | str, value: bytes | str) -> tuple[bytes, bytes]:
    if isinstance(name, str):
        name = name.encode("latin-1")
    if isinstance(value, str):
        value = value.encode("latin-1")
    if not isinstance(name, bytes) or not isinstance(value, bytes):
        raise ValueError(f"header names and values must be bytes or str: {name!r}: {value!r}")
    # RFC 9113, section 8.2.1
    if not name or any(c <= 0x20 or 0x41 <= c <= 0x5A or c >= 0x7F for c in name):
        raise ValueError(
            f"invalid header name {name!r}, HTTP/2 header names are lowercase and visible ASCII"
        )
    if b":" in name[1:]:
        raise ValueError(f"invalid header name {name!r}")
    if any(c in value for c in b"\r\n\x00"):
        raise ValueError(f"invalid value of header {name!r}")
    if value[:1] in (b" ", b"\t") or value[-1:] in (b" ", b"\t"):
        raise ValueError(f"value of header {name!r} is surrounded by whitespace")
    if name in _CONNECTION_SPECIFIC_HEADERS or (name == b"te" and value != b"trailers"):
        raise ValueError(f"connection-specific header {name!r} is not allowed in HTTP/2")
    return name, value


def encode_message(message: bytes, compressed: bool = False) -> bytes:
    """
    Frames a message for the wire: the compressed flag and the length, followed by the message.

    :param message: the (already compressed, if ``compressed`` is set) message
    :param compressed: whether the message is compressed with the ``grpc-encoding`` of the stream
    :return: the framed message
    """
    return MESSAGE_HEADER.pack(1 if compressed else 0, len(message)) + message


def compress(message: bytes, encoding: str) -> bytes:
    """Compresses a message with the given ``grpc-encoding`` (``gzip`` or ``deflate``)."""
    if encoding == "gzip":
        compressor = zlib.compressobj(wbits=16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        compressor = zlib.compressobj(wbits=zlib.MAX_WBITS)
    else:
        raise ValueError(f"unsupported grpc-encoding {encoding!r}")
    return compressor.compress(message) + compressor.flush()


def _decompress(message: bytes, encoding: str, max_length: int) -> bytes:
    if encoding == "gzip":
        decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj(wbits=zlib.MAX_WBITS)
    else:
        raise GrpcError(
            StatusCode.UNIMPLEMENTED,
            f"Message compressed with unsupported grpc-encoding {encoding!r}",
        )
    try:
        # decompress at most one byte more than allowed, so a compressed bomb is never inflated in full
        decompressed = decompressor.decompress(message, max_length + 1)
    except zlib.error as e:
        raise GrpcError(StatusCode.INTERNAL, f"Could not decompress message: {e}") from e
    if len(decompressed) > max_length:
        raise GrpcError(
            StatusCode.RESOURCE_EXHAUSTED,
            f"Received message larger than max ({max_length} bytes) after decompression",
        )
    # zlib returns what it could inflate from a truncated stream without an error, and its checksum is only verified
    # at the end. checked after the size, since decompression cut short by the limit doesn't reach the end either. an
    # empty message is accepted like grpc-core does.
    if message and not decompressor.eof:
        raise GrpcError(
            StatusCode.INTERNAL, "Could not decompress message: the compressed data is incomplete"
        )
    if decompressor.unused_data:
        raise GrpcError(
            StatusCode.INTERNAL,
            "Could not decompress message: data after the end of the compressed data",
        )
    return decompressed


class MessageDecoder:
    """
    Incrementally splits the body of a gRPC request into messages, and decompresses them.
    """

    def __init__(
        self,
        encoding: str | None = None,
        max_message_length: int = DEFAULT_MAX_RECEIVE_MESSAGE_LENGTH,
    ):
        """
        :param encoding: the ``grpc-encoding`` of the stream, used for messages with the compressed flag set
        :param max_message_length: the maximum length of a message, before and after decompression
        """
        self.encoding = (encoding or "identity").strip().lower()
        self.max_message_length = max_message_length
        self._buffer = bytearray()

    def feed(self, data: bytes):
        """Adds received data."""
        self._buffer += data

    @property
    def has_partial_message(self) -> bool:
        """Whether data of an incomplete message is buffered."""
        return bool(self._buffer)

    def next_message(self) -> bytes | None:
        """
        Returns the next complete message, decompressed, or ``None`` if no complete message is buffered.

        :raises GrpcError: if the message is too large, or cannot be decompressed
        """
        if len(self._buffer) < MESSAGE_HEADER.size:
            return None
        flag, length = MESSAGE_HEADER.unpack_from(self._buffer)
        if flag not in (0, 1):
            raise GrpcError(StatusCode.INTERNAL, f"Invalid compressed flag {flag} in message")
        if length > self.max_message_length:
            raise GrpcError(
                StatusCode.RESOURCE_EXHAUSTED,
                f"Received message larger than max ({length} vs. {self.max_message_length})",
            )
        end = MESSAGE_HEADER.size + length
        if len(self._buffer) < end:
            return None
        message = bytes(self._buffer[MESSAGE_HEADER.size : end])
        del self._buffer[:end]
        if flag:
            if self.encoding == "identity":
                raise GrpcError(
                    StatusCode.INTERNAL, "Compressed message received without a grpc-encoding"
                )
            message = _decompress(message, self.encoding, self.max_message_length)
        return message
