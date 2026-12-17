import typing as t

from .status import StatusCode

if t.TYPE_CHECKING:
    from .protocol import Metadata


class GrpcError(Exception):
    """
    An error that ends a gRPC call with the given status. Raise it from a handler or endpoint, and rolo sends
    the status to the client in the trailers, unless the call was already finished.
    """

    code: StatusCode
    details: str | None
    trailing_metadata: "Metadata | None"

    def __init__(
        self,
        code: StatusCode,
        details: str | None = None,
        trailing_metadata: "Metadata | None" = None,
    ):
        self.code = StatusCode(code)
        self.details = details
        self.trailing_metadata = trailing_metadata
        super().__init__(f"{self.code.name}: {details}" if details else self.code.name)


class CallCancelledError(GrpcError):
    """
    Raised by the blocking operations of a gRPC call when the call ended underneath the handler: the client reset
    the stream, the connection was lost, or the deadline expired. The call can no longer be finished, since the
    client is not listening anymore.
    """

    reset_code: int | None
    """The HTTP/2 ``RST_STREAM`` error code the client sent, or ``None`` if the client didn't reset the stream
    (for example when the connection was lost or the deadline expired)."""

    def __init__(
        self,
        code: StatusCode = StatusCode.CANCELLED,
        details: str | None = None,
        reset_code: int | None = None,
    ):
        self.reset_code = reset_code
        super().__init__(code, details)
