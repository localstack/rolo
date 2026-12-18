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

Like websocket requests, gRPC calls use an artificial HTTP method, `GRPC`, so routes opt in to gRPC calls.
The method is available as the constant `rolo.grpc.GRPC_METHOD`.
A `Router` matches a gRPC call only against rules that list `GRPC` in their methods: a rule without methods matches
any HTTP method, but no gRPC call, so endpoints that don't know gRPC never receive one.
Code that matches requests against the rules of a `Router` itself gets the same behavior with `Router.bind(request)`,
instead of `url_map.bind`.
For that, a `Router` keeps a copy of its rules for gRPC calls, which `add`, `add_rule` and `remove` keep up to date:
change the rules only through these methods, not through `url_map` itself.
The path of a gRPC call is the gRPC method, and the host comes from the `:authority` pseudo-header:

```python
from rolo import route
from rolo.grpc import GRPC_METHOD, GrpcRequest, StatusCode


@route("/echo.Echo/Bidi", methods=[GRPC_METHOD])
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

Blocking operations raise a `CallCancelledError` when the client cancels the call, the connection is lost, the
deadline expires, or the server shuts down (see "Threads" below).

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
`headers` are the request headers as received, `receive()` returns the request body in chunks as it arrives, and
`send_headers`, `send_data`, `send_trailers` and `reset` send exactly what you give them.
Use either the call or the stream for a call, not both.

The server enforces the deadline of a call: when it expires, the client gets a `DEADLINE_EXCEEDED` status.
A proxy that leaves the deadline to the upstream server sets `request.grpc_stream.enforce_deadline = False`.

## Proxying

`rolo.serving.twisted_grpc_proxy.GrpcStreamProxy` forwards gRPC calls to an upstream server over cleartext HTTP/2,
at the HTTP/2 stream level:

```python
from rolo import route
from rolo.grpc import GRPC_METHOD, GrpcRequest
from rolo.serving.twisted_grpc_proxy import GrpcStreamProxy

proxy = GrpcStreamProxy("http://127.0.0.1:50051")


@route("/<path:path>", methods=[GRPC_METHOD])
def forward(request: GrpcRequest, path: str):
    proxy.forward(request)
```

The proxy doesn't terminate gRPC: request headers (including `:authority` and `grpc-timeout`), response headers,
data and trailers go through exactly as they were sent, and a stream reset on either side resets the other one.
Flow control is coupled end to end, and there are no message size limits.
`forward` hands the call over to the proxy and returns right away: the call is then forwarded on the reactor thread,
so it holds no worker thread, however long it lives.
`request.call.add_done_callback` tells how the call ended, with the upstream's status in `call.code` and
`call.details`.

The proxy keeps a pool of connections to the upstream, and respects the number of concurrent streams the upstream
allows on a connection.
When the upstream can't be reached, the client gets an `UNAVAILABLE` status.

An upstream may refuse a call without processing it: when it closes a connection with a GOAWAY frame, like a grpc-go
server does at its `MaxConnectionAge`, it refuses the calls whose streams are above the GOAWAY's `last_stream_id`,
and it may reset a stream with `REFUSED_STREAM`.
Such a call is safe to replay, so the proxy forwards it again, after a GOAWAY on another connection, up to three
times.
For that, the proxy keeps the request data it sent for a call, up to 1 MiB, until the upstream answers the call or
consumes its data.
A call the proxy can't replay fails, with an `UNAVAILABLE` status after a GOAWAY, and with the `REFUSED_STREAM`
reset otherwise.

## Idle connections

Twisted closes connections that were idle for the site's `timeOut` (60 seconds by default).
gRPC streams may stay silent for much longer, like a Pub/Sub StreamingPull while no messages flow, so a connection
with an open gRPC stream pings the client instead, and stays open as long as the client answers.

## Stream resets

Twisted 26.10 and later protect HTTP/2 connections against floods of stream resets (Rapid Reset, CVE-2023-44487):
a client that resets more streams than a burst limit allows, or more per second than a rate limit allows in the long
run, loses the connection, with all calls on it.
gRPC clients reset a stream for each call they cancel, and each deadline they enforce themselves, so a client that
cancels many calls on one connection can run into these limits.
`TwistedGateway` keeps Twisted's limits by default, and lets you change them for connections that serve gRPC:

```python
site = TwistedGateway(gateway, grpc=True)
site.resetTokenBurst = 10_000
site.resetTokenRate = 1_000
```

Older versions of Twisted don't limit stream resets at all, and ignore these settings.

## Flow control

HTTP/2 flow control limits how much a client may send before the server acknowledges it, with a window for each
stream and one for the connection, which all its streams share.
HTTP/2's default window is 64 KiB, and an upload gets at most one window per round trip: 64 KiB windows limit an
upload to about 6 MiB/s for a client 10 ms away.
The data of a call is acknowledged on the stream once the handler consumed it, and on the connection as it arrives,
so a handler that reads slowly holds back its own call, but not the others on the connection.
The stream's window therefore bounds how much the server holds for a handler that doesn't read, and a connection
carries up to 100 concurrent calls.

So, like in grpc-go, the window of each call starts at HTTP/2's default 64 KiB, and grows only as far as the call
needs it:

* While the data of calls arrives, the server estimates the connection's bandwidth-delay product: it sends a PING,
  and counts the bytes that arrive until the PING's ACK. When they come close to the estimate, the client sent as
  much as the windows allowed, and the estimate grows to twice as much. The windows may grow up to that estimate, and
  the estimate up to `streamWindowSize`, 1 MiB by default. Once it got there, the server sends no more PINGs.
  Unlike grpc-go, the estimate doesn't also need to show more bandwidth to grow: on the same host, where the server's
  reactor thread limits the bandwidth, it stopped at a random fraction of `streamWindowSize`, and uploads were up to
  a quarter slower.
  A client that sends less, like with small calls now and then, doesn't grow the estimate, and gets few PINGs: the
  server sends one only once a full DATA frame of 16 KiB, or as much in smaller ones, arrived since the last.
* A call's window grows only while its handler keeps up with the client: when the handler had to wait for data, the
  window grows by as much as the handler read meanwhile, so it doubles with every window the handler reads. A
  handler that is slower than the client keeps the default window.

A handler that doesn't read holds no more than 64 KiB of its call.
HTTP/2 can't shrink a window again, so a handler that read and then stops holds no more than 64 KiB and what it read,
up to `streamWindowSize`.
Since every call starts at 64 KiB, a short upload from a client far away is slower than with static windows of
`streamWindowSize`, while its window grows over the first round trips.
With grpcio as client 50 ms away, an upload of 1 MiB took 0.26 s instead of 0.11 s with static windows of 1 MiB;
from about 8 to 16 MiB on, uploads were faster than with the static windows.
The server keeps advertising the default window in its SETTINGS frame, so the other requests on a connection that
serves gRPC get Twisted's windows.
The connection's window is opened to 4 MiB right after the connection is made: it doesn't bound how much the server
holds, since the data of calls is acknowledged on the connection as it arrives.

`TwistedGateway` lets you change both, between 65,535 bytes (HTTP/2's default) and 2,147,483,647 bytes:

```python
site = TwistedGateway(gateway, grpc=True)
site.streamWindowSize = 16 * 1024 * 1024
site.connectionWindowSize = 64 * 1024 * 1024
```

A larger `streamWindowSize` makes uploads from clients far away faster, and lets a handler that stopped reading hold
more of its call.
With `streamWindowSize = 65535`, the windows don't grow, and the server sends no PINGs for them.

`GrpcStreamProxy` receives the upstream's responses the same way: the window of a call's response grows while the
client keeps up with the response, as far as the connection to the upstream needs, up to the proxy's
`stream_window_size`, and its `connection_window_size` sets the window of each connection to the upstream.
The proxy passes the response on to the client as far as the client's own window allows, which doesn't show that the
client read any of it, so the window grows only by what the client acknowledged with WINDOW_UPDATE frames: a call
whose client acknowledges nothing holds no more than 64 KiB of the response in the proxy, however large the window
the client started with.
Likewise, the window of a call the proxy forwards grows only while the upstream keeps up with the request, by what the
upstream acknowledged.

A WINDOW_UPDATE frame doesn't tell why the peer sent it, so the proxy takes every one that covers data it sent on the
stream as the peer having read that data.
That is right for a peer that acknowledges data once its application read it.
A peer that acknowledges data as it arrives, or that enlarges the window of a stream after it received data on it,
can grow the proxy's window without reading: the proxy then holds up to 64 KiB and what the peer acknowledged, and
never more than `stream_window_size`, which is what it held with static windows.

Until a peer acknowledges data, the proxy can't tell whether it reads, so a peer that acknowledges in large steps gets
a window of 64 KiB until its first step.
grpcio acknowledges often enough: through a proxy whose upstream is 1 ms away, downloads of 256 MiB were as fast as
with static windows of 1 MiB, and those of 64 MiB about 15% slower.
A peer with a large window that acknowledges only once it read half of it, as h2 does, is slower to start: with the
upstream 50 ms away, a download of 32 MiB took 4.4 s instead of 3.4 s for a client with a window of 4 MiB, and 17 s
for one with 32 MiB.

## Threads

Each gRPC call runs in a thread of the reactor's threadpool for its whole lifetime, like websockets do, unless it is
handed over to a `GrpcStreamProxy`.
Long-lived streaming calls therefore count against the size of the threadpool.

A server that shuts down may stop the reactor's threadpool before the reactor, to let the requests in flight finish,
and wait for the threadpool's threads.
A call whose handler waits for the client, in `receive()` or in `send()` while the client doesn't read, would hold up
that wait.
So once the threadpool is being stopped, such a call ends within half a second of waiting, with an `UNAVAILABLE`
status (or a reset, if response data is still queued), and the blocking operation raises a `CallCancelledError`.
Calls that don't wait for the client finish as usual.
A call that arrives while the threadpool is being stopped, which accepts no more work then, ends with an
`UNAVAILABLE` status before its handler starts, so the client may retry it on another server.
The callbacks of `call.add_done_callback` run in a thread of the threadpool, and in a thread of their own for the
calls that end while the threadpool is being stopped, since it accepts no more work then.
