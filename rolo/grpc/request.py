import functools
import logging
import time
import typing as t

from werkzeug._internal import _wsgi_decoding_dance
from werkzeug.datastructures import EnvironHeaders, Headers, MultiDict
from werkzeug.exceptions import HTTPException
from werkzeug.sansio.request import Request as _SansIORequest
from werkzeug.wsgi import _get_server

from .adapter import GrpcEnvironment, GrpcListener, GrpcStreamAdapter
from .call import GrpcCall
from .errors import CallCancelledError, GrpcError
from .protocol import GRPC_METHOD, Metadata, decode_metadata
from .status import StatusCode, from_http_status

LOG = logging.getLogger(__name__)


class GrpcRequest(_SansIORequest):
    """
    A gRPC call as an HTTP request. The request method is the artificial ``GRPC`` method, so routes have to opt in
    to gRPC calls, like with ``@route("/<path:path>", methods=[GRPC_METHOD])``, and endpoints that don't know gRPC never
    receive one: a ``Router`` doesn't match gRPC calls against rules without methods. The path is the gRPC method,
    like ``/google.pubsub.v1.Publisher/Publish``, and the host comes from the ``:authority`` pseudo-header.

    The request has no body: the endpoint exchanges messages with the client through ``call``, or forwards the
    HTTP/2 stream verbatim through ``grpc_stream``.
    """

    call: GrpcCall
    """The message-level API of the call. Handlers may replace it with a wrapper, for example to record messages."""

    def __init__(self, environ: GrpcEnvironment):
        """
        Creates a new request from the given ``GrpcEnvironment``, a sans-IO WSGI-like environment with an additional
        ``rolo.grpc`` key that holds the ``GrpcStreamAdapter`` of the call.

        :param environ: the GrpcEnvironment
        """
        raw_headers = environ.get("rolo.headers")
        if raw_headers is not None:
            headers = Headers(
                MultiDict([(k.decode("latin-1"), v.decode("latin-1")) for (k, v) in raw_headers])
            )
        else:
            headers = Headers(EnvironHeaders(environ))

        super().__init__(
            method=environ.get("REQUEST_METHOD", GRPC_METHOD),
            scheme=environ.get("wsgi.url_scheme", "http"),
            server=_get_server(environ),
            root_path=_wsgi_decoding_dance(environ.get("SCRIPT_NAME") or ""),
            path=_wsgi_decoding_dance(environ.get("PATH_INFO") or ""),
            query_string=environ.get("QUERY_STRING", "").encode("latin1"),
            headers=headers,
            remote_addr=environ.get("REMOTE_ADDR"),
        )
        self.environ = environ
        self.shallow = True  # compatibility with werkzeug.Request
        self.call = GrpcCall(self.grpc_stream)
        self._metadata = None

    @property
    def grpc_stream(self) -> GrpcStreamAdapter:
        """The passthrough API of the call's HTTP/2 stream, see ``GrpcStreamAdapter``."""
        return self.environ["rolo.grpc"]

    @property
    def authority(self) -> str | None:
        """The ``:authority`` pseudo-header of the request."""
        for name, value in self.grpc_stream.headers:
            if name == b":authority":
                return value.decode("latin-1")
        return None

    @property
    def grpc_service(self) -> str:
        """The fully qualified service name, like ``google.pubsub.v1.Publisher``."""
        return self.path.strip("/").rpartition("/")[0]

    @property
    def grpc_method(self) -> str:
        """The method name, like ``Publish``."""
        return self.path.strip("/").rpartition("/")[2]

    @property
    def metadata(self) -> Metadata:
        """The metadata the client sent, without pseudo-headers and reserved headers like ``grpc-timeout``."""
        if self._metadata is None:
            self._metadata = decode_metadata(self.grpc_stream.headers)
        return self._metadata

    @property
    def deadline(self) -> float | None:
        """The deadline of the call as a ``time.monotonic()`` value, or ``None`` if the call has no timeout."""
        return self.grpc_stream.deadline

    def time_remaining(self) -> float | None:
        """The seconds left until the deadline (at least 0), or ``None`` if the call has no timeout."""
        deadline = self.deadline
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    @classmethod
    def listener(cls, fn: t.Callable[["GrpcRequest"], None]) -> GrpcListener:
        """
        Turns a function that handles a ``GrpcRequest`` into a ``GrpcListener`` that servers can call. Exceptions
        raised by the function end the call with a status: a ``GrpcError`` with its own, a werkzeug
        ``HTTPException`` with the matching one (see ``status_for_http_error``), and any other exception with
        ``UNKNOWN``. A function that returns without ending the call ends it with ``OK``. Example::

            @GrpcRequest.listener
            def app(request: GrpcRequest):
                for message in request.call:
                    request.call.send(message)

        :param fn: the function to wrap
        :return: a GrpcListener
        """

        @functools.wraps(fn)
        def application(*args):
            request = cls(args[-1])
            try:
                fn(*args[:-1] + (request,))
            except CallCancelledError:
                # the client is gone, there's no one to send a status to
                pass
            except GrpcError as e:
                finish_call(request, e.code, e.details, e.trailing_metadata)
            except HTTPException as e:
                finish_call(request, *status_for_http_error(request, e.code, e.description))
            except Exception as e:
                LOG.exception("exception while handling gRPC call %s", request.path)
                finish_call(request, StatusCode.UNKNOWN, f"Exception calling application: {e}")
            finally:
                finish_call(request, StatusCode.OK)

        return application


def status_for_http_error(
    request: GrpcRequest, status_code: int | None, details: str | None = None
) -> tuple[StatusCode, str | None]:
    """
    Maps an HTTP error that came up while handling a gRPC call to a gRPC status, as described in
    https://github.com/grpc/grpc/blob/master/doc/http-grpc-status-mapping.md, so ``404 Not Found`` becomes
    ``UNIMPLEMENTED``. ``405 Method Not Allowed`` becomes ``UNIMPLEMENTED`` as well: a route matches the path of the
    call, but not the ``GRPC`` method, which for gRPC is a method that doesn't exist, like when no route matches.

    :param request: the gRPC request
    :param status_code: the HTTP status code
    :param details: the message of the error
    :return: the status code and message to end the call with
    """
    if status_code == 405:
        return StatusCode.UNIMPLEMENTED, f"Method not found: {request.path}"
    return from_http_status(status_code), details


def finish_call(
    request: GrpcRequest,
    code: StatusCode,
    details: str | None = None,
    trailing_metadata: Metadata | None = None,
):
    """
    Finishes the call with the given status, unless it has ended already, or the stream was handed off. Invalid
    trailing metadata ends the call with ``INTERNAL`` instead, and errors are logged rather than raised.
    """
    if request.call.done or getattr(request.grpc_stream, "handed_off", False):
        return
    try:
        request.call.finish(code, details, trailing_metadata)
    except CallCancelledError:
        pass
    except ValueError as e:
        # invalid trailing metadata, the status still needs to go out
        LOG.warning("could not finish gRPC call %s: %s", request.path, e)
        try:
            request.call.finish(StatusCode.INTERNAL, f"Invalid trailing metadata: {e}")
        except Exception:
            LOG.exception("could not finish gRPC call %s", request.path)
    except Exception:
        LOG.exception("could not finish gRPC call %s", request.path)
