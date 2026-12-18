"""
Server-side gRPC support. rolo implements the gRPC over HTTP/2 transport: message framing, compression, metadata,
deadlines and status. Messages are bytes, serializing them (like with protobuf) is up to the application.

A gRPC call reaches the application as a ``GrpcRequest`` with the artificial ``GRPC`` request method (``GRPC_METHOD``). Its ``call``
is the message-level API, and its ``grpc_stream`` gives access to the HTTP/2 stream itself, for proxies.
"""

from .adapter import GrpcEnvironment, GrpcListener, GrpcStreamAdapter
from .call import GrpcCall
from .errors import CallCancelledError, GrpcError
from .protocol import GRPC_METHOD, Metadata, RawHeaders
from .request import GrpcRequest
from .status import StatusCode

__all__ = [
    "GRPC_METHOD",
    "CallCancelledError",
    "GrpcCall",
    "GrpcEnvironment",
    "GrpcError",
    "GrpcListener",
    "GrpcRequest",
    "GrpcStreamAdapter",
    "Metadata",
    "RawHeaders",
    "StatusCode",
]
