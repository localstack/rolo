gRPC
====

Rolo can serve gRPC calls natively through Twisted (see [serving](serving.md)), next to regular HTTP requests and
websockets, on the same port and even on the same HTTP/2 connection.
Rolo implements the gRPC over HTTP/2 transport: message framing, compression, metadata, deadlines and status.
Messages are bytes: serializing them, for example with protobuf, is up to your application.

## Enabling gRPC

gRPC serving is opt-in, and requires Twisted's HTTP/2 support (`pip install twisted[http2]`):

```python
from rolo.serving.twisted import TwistedGateway

site = TwistedGateway(gateway, grpc=True)
```

The server then treats each HTTP/2 `POST` request with a gRPC content type (`application/grpc`,
`application/grpc+proto`, ...) as a gRPC call. HTTP/2 is used either with prior knowledge over cleartext, or through
ALPN over TLS. gRPC-Web is not gRPC, and is served like any other HTTP request.

## gRPC requests

Like websocket requests, gRPC calls use an artificial HTTP method, `GRPC`, so routes opt in to gRPC calls, and
endpoints that don't know gRPC never receive one.
The path of a gRPC call is the gRPC method, and the host comes from the `:authority` pseudo-header:

```python
from rolo import route
from rolo.grpc import GrpcRequest, StatusCode


@route("/echo.Echo/Bidi", methods=["GRPC"])
def bidi(request: GrpcRequest):
    for message in request.call:
        request.call.send(message)
    request.call.finish(StatusCode.OK)
```

The route needs to be added to a `Router` that is served through a `Gateway` with the `RouterHandler`.
`Gateway.accept_grpc` runs the handler chain for each call, as soon as the request headers arrive.

A `GrpcRequest` is a werkzeug sans-IO request, so handlers can read `method`, `path`, `host`, `headers`, `environ`,
`scheme` or `remote_addr` as for any other request.
It also has the call's `metadata`, `deadline` (a `time.monotonic()` value), `grpc_service` and `grpc_method`.

## The call

`GrpcRequest.call` is the message-level API of the call. It works for all four kinds of gRPC methods: unary,
server streaming, client streaming, and bidirectional streaming.

* `receive()` returns the next message from the client, or `None` once the client ended the request.
  You can also iterate over the call.
* `send(message)` sends a message to the client. It blocks while the client's flow-control window is exhausted.
* `finish(code, details, trailing_metadata)` ends the call with a status.
  If nothing was sent before, the status is the whole response.
* `abort(error_code)` resets the stream, which the client sees as cancelled.
* `initial_metadata` is sent with the first message or the status, so handlers can add to it until then.
  `send_initial_metadata()` sends it right away.
* `cancelled`, `done`, `deadline`, `time_remaining()` and `add_done_callback(fn)` tell how and when the call ends.

Metadata is a list of `(key, value)` tuples. The values of keys ending with `-bin` are bytes, all others are strings.

Blocking operations raise a `CallCancelledError` when the client cancels the call, the connection is lost, or the
deadline expires.

One thread can receive messages while another one sends, which is what bidirectional streaming needs.
The call must never be used from the Twisted reactor thread.

## Status and errors

A call that is still open after the handler chain is finished with a status:

* An exception raised in a request handler: a `GrpcError` ends the call with its own status, a werkzeug
  `HTTPException` with the matching status (`NotFound` becomes `UNIMPLEMENTED`, for example), and any other exception
  with `UNKNOWN`.
* No handler took care of the call: `UNIMPLEMENTED`. This is what a client gets for a method no route matches.
* An endpoint that returned normally: `OK`.
* A handler that responded with an HTTP status: the matching gRPC status.

Exception handlers can map exceptions to a status themselves, with `context.request.call.finish(...)`.

The `Response` of the handler chain is never sent for a gRPC call, so headers that response handlers add to it don't
reach the client.

## Passthrough

`GrpcRequest.grpc_stream` gives access to the HTTP/2 stream itself, which lets a proxy forward a call verbatim:
`headers` are the request headers as received, `receive()` returns the DATA chunks as they arrive, and
`send_headers`, `send_data`, `send_trailers` and `reset` send exactly what you give them.
Use either the call or the stream for a call, not both.

The server enforces the deadline of a call: when it expires, the client gets a `DEADLINE_EXCEEDED` status.
A proxy that leaves the deadline to the upstream server sets `request.grpc_stream.enforce_deadline = False`.

## Threads

Each gRPC call runs in a thread of the reactor's threadpool for its whole lifetime, like websockets do.
Long-lived streaming calls therefore count against the size of the threadpool.
