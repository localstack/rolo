"""Tests for the sans-IO parts of ``rolo.grpc``."""

import gzip
import zlib

import pytest

from rolo.grpc import GrpcError, StatusCode
from rolo.grpc.protocol import (
    MessageDecoder,
    compress,
    decode_metadata,
    encode_message,
    encode_metadata,
    format_timeout,
    is_grpc_content_type,
    is_grpc_request,
    parse_timeout,
    percent_decode,
    percent_encode,
    status_trailers,
    validate_headers,
)
from rolo.grpc.status import from_http_status


@pytest.mark.parametrize(
    "content_type, expected",
    [
        (b"application/grpc", True),
        (b"application/grpc+proto", True),
        ("application/grpc+json", True),
        (b"application/grpc; charset=utf-8", True),
        (b"Application/GRPC", True),
        (b"application/grpc-web", False),
        (b"application/grpc-web+proto", False),
        (b"application/grpc-web-text", False),
        (b"application/grpcx", False),
        (b"application/json", False),
        (None, False),
    ],
)
def test_is_grpc_content_type(content_type, expected):
    assert is_grpc_content_type(content_type) is expected


def test_is_grpc_request():
    assert is_grpc_request([(b":method", b"POST"), (b"content-type", b"application/grpc")])
    assert not is_grpc_request([(b":method", b"GET"), (b"content-type", b"application/grpc")])
    assert not is_grpc_request([(b":method", b"POST"), (b"content-type", b"text/plain")])
    assert not is_grpc_request([(b":method", b"POST")])


@pytest.mark.parametrize(
    "value, seconds",
    [
        ("1H", 3600),
        ("2M", 120),
        ("5S", 5),
        (b"100m", 0.1),
        ("250u", 0.00025),
        ("99999999n", 0.099999999),
    ],
)
def test_parse_timeout(value, seconds):
    assert parse_timeout(value) == pytest.approx(seconds)


@pytest.mark.parametrize("value", ["", "5", "S", "123456789S", "1.5S", "-1S", "5s"])
def test_parse_timeout_invalid(value):
    with pytest.raises(ValueError):
        parse_timeout(value)


@pytest.mark.parametrize("seconds", [0, 0.000001, 0.1, 1.5, 3600, 10**9])
def test_format_timeout(seconds):
    value = format_timeout(seconds)
    assert len(value) <= 9
    assert parse_timeout(value) == pytest.approx(seconds, rel=1e-6, abs=1e-9)


def test_percent_encoding():
    message = "100% wrong: ünïcode\nnewline"
    encoded = percent_encode(message)
    assert encoded == b"100%25 wrong: %C3%BCn%C3%AFcode%0Anewline"
    assert percent_decode(encoded) == message
    # malformed escapes are kept
    assert percent_decode(b"50%zz%2") == "50%zz%2"


def test_metadata_round_trip():
    metadata = [
        ("x-custom", "value"),
        ("x-custom", "second value"),
        ("X-Upper", "lowercased"),
        ("x-binary-bin", b"\x00\x01\xfe\xff"),
    ]
    headers = encode_metadata(metadata)

    assert headers == [
        (b"x-custom", b"value"),
        (b"x-custom", b"second value"),
        (b"x-upper", b"lowercased"),
        (b"x-binary-bin", b"AAH+/w"),
    ]
    assert decode_metadata([(b":path", b"/a/b"), (b"te", b"trailers"), *headers]) == [
        ("x-custom", "value"),
        ("x-custom", "second value"),
        ("x-upper", "lowercased"),
        ("x-binary-bin", b"\x00\x01\xfe\xff"),
    ]


def test_decode_metadata_binary_values():
    headers = [(b"x-bin", b"AAE="), (b"x-joined-bin", b"AAE, AgM=")]

    assert decode_metadata(headers) == [
        ("x-bin", b"\x00\x01"),
        ("x-joined-bin", b"\x00\x01"),
        ("x-joined-bin", b"\x02\x03"),
    ]


@pytest.mark.parametrize(
    "metadata",
    [
        [("grpc-status", "0")],
        [("content-type", "text/plain")],
        [(":path", "/")],
        [("invalid key", "value")],
        [("x-key", "line\nbreak")],
        [("x-key", "ünïcode")],
    ],
)
def test_encode_metadata_invalid(metadata):
    with pytest.raises(ValueError):
        encode_metadata(metadata)


def test_status_trailers():
    assert status_trailers(StatusCode.OK) == [(b"grpc-status", b"0")]
    assert status_trailers(
        StatusCode.NOT_FOUND, "not found", [(b"x-key", b"value")], trailers_only=True
    ) == [
        (b":status", b"200"),
        (b"content-type", b"application/grpc"),
        (b"grpc-status", b"5"),
        (b"grpc-message", b"not found"),
        (b"x-key", b"value"),
    ]


def test_validate_headers():
    assert validate_headers([(":status", "200"), ("x-key", b"value")]) == [
        (b":status", b"200"),
        (b"x-key", b"value"),
    ]
    assert validate_headers([(b"grpc-status", b"0"), (b"te", b"trailers")], trailers=True) == [
        (b"grpc-status", b"0"),
        (b"te", b"trailers"),
    ]


@pytest.mark.parametrize(
    "headers",
    [
        [(b":status", b"200"), (b"X-Key", b"value")],
        [(b"x-key", b"value"), (b":status", b"200")],
        [(b":status", b"200"), (b"connection", b"keep-alive")],
        [(b":status", b"200"), (b"te", b"gzip")],
        [(b":status", b"200"), (b"x-key", b"a\r\nb")],
        [(b":status", b"200"), (b"x-key", b" padded")],
        [(b":status", b"200"), (b"", b"value")],
        [(b":status", b"200"), (b"x key", b"value")],
        [(b":status", b"200"), (b"x:key", b"value")],
        # response headers need exactly one valid :status, and no other pseudo-headers
        [(b"content-type", b"application/grpc")],
        [(b":status", b"200"), (b":status", b"200")],
        [(b":status", b"200"), (b":path", b"/")],
        [(b":status", b"200"), (b":custom", b"value")],
        [(b":status", b"ok")],
    ],
)
def test_validate_headers_invalid(headers):
    with pytest.raises(ValueError):
        validate_headers(headers)


def test_validate_trailers_invalid():
    with pytest.raises(ValueError):
        validate_headers([(b":status", b"200")], trailers=True)


def test_message_decoder_splits_and_joins_chunks():
    data = encode_message(b"first") + encode_message(b"") + encode_message(b"third" * 1000)
    decoder = MessageDecoder()
    messages = []
    # feed byte by byte to cover all split points
    for i in range(len(data)):
        decoder.feed(data[i : i + 1])
        while (message := decoder.next_message()) is not None:
            messages.append(message)

    assert messages == [b"first", b"", b"third" * 1000]
    assert not decoder.has_partial_message


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_message_decoder_decompresses(encoding):
    decoder = MessageDecoder(encoding=encoding)
    decoder.feed(encode_message(compress(b"payload" * 100, encoding), compressed=True))
    decoder.feed(encode_message(b"uncompressed"))

    assert decoder.next_message() == b"payload" * 100
    assert decoder.next_message() == b"uncompressed"


def test_message_decoder_limits():
    decoder = MessageDecoder(max_message_length=10)
    decoder.feed(encode_message(b"x" * 11)[:5])
    with pytest.raises(GrpcError) as e:
        decoder.next_message()
    assert e.value.code == StatusCode.RESOURCE_EXHAUSTED

    # a compressed message may not inflate beyond the limit either
    decoder = MessageDecoder(encoding="gzip", max_message_length=1000)
    decoder.feed(encode_message(gzip.compress(b"\x00" * 1_000_000), compressed=True))
    with pytest.raises(GrpcError) as e:
        decoder.next_message()
    assert e.value.code == StatusCode.RESOURCE_EXHAUSTED


def test_message_decoder_errors():
    decoder = MessageDecoder()
    decoder.feed(encode_message(b"x", compressed=True))
    with pytest.raises(GrpcError) as e:
        decoder.next_message()
    assert e.value.code == StatusCode.INTERNAL

    decoder = MessageDecoder(encoding="snappy")
    decoder.feed(encode_message(b"x", compressed=True))
    with pytest.raises(GrpcError) as e:
        decoder.next_message()
    assert e.value.code == StatusCode.UNIMPLEMENTED

    decoder = MessageDecoder(encoding="deflate")
    decoder.feed(encode_message(b"not deflated", compressed=True))
    with pytest.raises(GrpcError) as e:
        decoder.next_message()
    assert e.value.code == StatusCode.INTERNAL

    decoder = MessageDecoder()
    decoder.feed(b"\x02\x00\x00\x00\x00")
    with pytest.raises(GrpcError) as e:
        decoder.next_message()
    assert e.value.code == StatusCode.INTERNAL


PAYLOAD = b"hello world " * 100


@pytest.mark.parametrize(
    "encoding, compressed, details",
    [
        # gzip ends with a CRC-32 and the length, deflate (zlib) with an Adler-32 checksum
        ("gzip", compress(PAYLOAD, "gzip")[:-8], "incomplete"),
        ("deflate", compress(PAYLOAD, "deflate")[:-4], "incomplete"),
        ("gzip", compress(PAYLOAD, "gzip")[:15], "incomplete"),
        ("gzip", compress(PAYLOAD, "gzip") + b"junk", "after the end"),
        ("gzip", compress(b"hello ", "gzip") + compress(b"world", "gzip"), "after the end"),
    ],
    ids=[
        "gzip-trailer-missing",
        "deflate-checksum-missing",
        "cut-in-the-middle",
        "trailing-bytes",
        "two-streams",
    ],
)
def test_message_decoder_rejects_incomplete_compression(encoding, compressed, details):
    """Like grpc-core, a compressed message must be exactly one complete stream."""
    decoder = MessageDecoder(encoding=encoding)
    decoder.feed(encode_message(compressed, compressed=True))

    with pytest.raises(GrpcError) as e:
        decoder.next_message()

    assert e.value.code == StatusCode.INTERNAL
    assert details in e.value.details


def test_message_decoder_accepts_empty_compressed_message():
    """grpc-core accepts an empty message with the compressed flag set, although it sends them uncompressed."""
    decoder = MessageDecoder(encoding="gzip")
    decoder.feed(encode_message(b"", compressed=True))

    assert decoder.next_message() == b""


def test_compress_round_trip():
    assert gzip.decompress(compress(b"data", "gzip")) == b"data"
    assert zlib.decompress(compress(b"data", "deflate")) == b"data"
    with pytest.raises(ValueError):
        compress(b"data", "snappy")


@pytest.mark.parametrize(
    "status, code",
    [
        (400, StatusCode.INTERNAL),
        (401, StatusCode.UNAUTHENTICATED),
        (403, StatusCode.PERMISSION_DENIED),
        (404, StatusCode.UNIMPLEMENTED),
        (429, StatusCode.UNAVAILABLE),
        (502, StatusCode.UNAVAILABLE),
        (503, StatusCode.UNAVAILABLE),
        (504, StatusCode.UNAVAILABLE),
        (500, StatusCode.UNKNOWN),
        (418, StatusCode.UNKNOWN),
    ],
)
def test_from_http_status(status, code):
    assert from_http_status(status) == code
