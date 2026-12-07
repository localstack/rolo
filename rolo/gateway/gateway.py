import logging
import typing as t

from werkzeug.exceptions import HTTPException

from ..grpc.errors import GrpcError
from ..grpc.request import GrpcRequest, finish_call, status_for_http_error
from ..grpc.status import StatusCode
from ..request import Request
from ..response import Response
from ..websocket.request import WebSocketRequest
from .chain import ExceptionHandler, Handler, HandlerChain, RequestContext

LOG = logging.getLogger(__name__)


class Gateway:
    """
    A Gateway creates new ``HandlerChain`` instances for each request and processes requests through them.
    """

    request_handlers: list[Handler]
    response_handlers: list[Handler]
    finalizers: list[Handler]
    exception_handlers: list[ExceptionHandler]

    def __init__(
        self,
        request_handlers: list[Handler] = None,
        response_handlers: list[Handler] = None,
        finalizers: list[Handler] = None,
        exception_handlers: list[ExceptionHandler] = None,
        context_class: t.Type[RequestContext] = None,
    ) -> None:
        super().__init__()
        self.request_handlers = request_handlers if request_handlers is not None else []
        self.response_handlers = response_handlers if response_handlers is not None else []
        self.exception_handlers = exception_handlers if exception_handlers is not None else []
        self.finalizers = finalizers if finalizers is not None else []
        self.context_class = context_class or RequestContext

    def new_chain(self) -> HandlerChain:
        """
        Factory method for ``HandlerChain`` instances. This is called by ``process`` on every request, and can be
        overwritten by subclasses if they have custom ``HandlerChains``.

        :return: A new HandlerChain instance to handle one single request/response cycle.
        """
        return HandlerChain(
            self.request_handlers,
            self.response_handlers,
            self.finalizers,
            self.exception_handlers,
        )

    def process(self, request: Request, response: Response):
        """
        Called by the webserver integration, process creates a new ``HandlerChain``, a new ``RequestContext``, wraps
        the given request in the context, and then hands it to the handler chain via ``HandlerChain.handle``.

        :param request: The HTTP request coming from the webserver.
        :param response: The response object to be populated for
        :return:
        """
        chain = self.new_chain()

        context = self.context_class(request)

        chain.handle(context, response)

    def accept(self, request: WebSocketRequest):
        """
        Similar to ``process``, this method is called by webservers specifically for ``WebSocketRequest``.

        :param request: The incoming websocket request.
        """
        response = Response(status=101)
        self.process(request, response)

        # only send the populated response if the websocket hasn't already done so before
        if response.status_code != 101:
            if request.is_upgraded():
                return
            if request.is_rejected():
                return
            request.reject(response)

    def accept_grpc(self, request: GrpcRequest):
        """
        Similar to ``process``, this method is called by webservers specifically for ``GrpcRequest``. It runs the
        handler chain (request handlers, exception handlers, response handlers and finalizers) with a ``Response``
        whose status is 0. Handlers and endpoints handle the call through ``request.call`` or
        ``request.grpc_stream``, so the response is never sent, and its headers never reach the client.

        If the call is still open after the handler chain, it is finished with a status derived from what happened:

        * an exception was raised in a request handler: a ``GrpcError`` ends the call with its status, a werkzeug
          ``HTTPException`` with the matching status (see ``rolo.grpc.request.status_for_http_error``, a
          ``MethodNotAllowed`` becomes ``UNIMPLEMENTED``), and any other exception with ``UNKNOWN``.
        * the response status is still 0, since no handler took care of the call: ``UNIMPLEMENTED``.
        * the response status is 2xx: ``OK``.
        * any other response status: the matching status (see ``status_for_http_error``), with the response body
          as message.

        To map exceptions to a status yourself, finish the call in an exception handler with
        ``context.request.call.finish(...)``.

        :param request: The incoming gRPC request.
        """
        errors: list[Exception] = []

        def _record_exception(_chain, exception, _context, _response):
            errors.append(exception)

        chain = self.new_chain()
        # copy the list, the chain shares it with the gateway
        chain.exception_handlers = [*chain.exception_handlers, _record_exception]
        context = self.context_class(request)
        response = Response(status=0)

        chain.handle(context, response)

        if request.call.done or request.grpc_stream.handed_off:
            return

        if errors:
            error = errors[-1]
            if isinstance(error, GrpcError):
                finish_call(request, error.code, error.details, error.trailing_metadata)
            elif isinstance(error, HTTPException):
                finish_call(request, *status_for_http_error(request, error.code, error.description))
            else:
                finish_call(request, StatusCode.UNKNOWN, f"Exception calling application: {error}")
        elif not response.status_code:
            finish_call(request, StatusCode.UNIMPLEMENTED, f"Method not found: {request.path}")
        elif 200 <= response.status_code < 300:
            finish_call(request, StatusCode.OK)
        else:
            details = response.get_data(as_text=True)[:1024] or response.status
            finish_call(request, *status_for_http_error(request, response.status_code, details))
