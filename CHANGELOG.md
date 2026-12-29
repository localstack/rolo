# Changelog

The notable changes of each rolo release. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The releases up to 0.8.9 are described in the
[GitHub releases](https://github.com/localstack/rolo/releases).

## Unreleased

### Fixed

- The ASGI bridge dropped the body of the last `http.request` event. Servers like uvicorn send the last chunk of a
  request there, so handlers got a truncated body, or an empty one if the request fit into a single event.

## 0.9.1 - 2026-12-18

### Added

- `rolo.grpc.GRPC_METHOD`, the request method of gRPC calls (`"GRPC"`), to reference instead of hardcoding it.

## 0.9.0 - 2026-12-17

### Added

- Native gRPC serving through Twisted: `TwistedGateway(gateway, grpc=True)` serves gRPC calls over HTTP/2, next to
  other requests on the same connection. The calls reach the gateway as `rolo.grpc.GrpcRequest` through
  `Gateway.accept_grpc`, see [gRPC](docs/grpc.md).
  ([#71](https://github.com/localstack/rolo/pull/71))
- `rolo.serving.twisted_grpc_proxy.GrpcStreamProxy`, which forwards gRPC calls to an upstream server at the HTTP/2
  stream level. ([#71](https://github.com/localstack/rolo/pull/71))
- `Router.bind(request)`, which matches a request against the rules of a router the way `Router.dispatch` does,
  including gRPC calls. ([#71](https://github.com/localstack/rolo/pull/71))
- `TwistedGateway.streamWindowSize` and `connectionWindowSize` set the HTTP/2 flow-control windows of connections
  that serve gRPC: the size the window of each gRPC call may grow to, 1 MiB by default, and the window of the
  connection, 4 MiB by default. `resetTokenBurst` and `resetTokenRate` set the limits of Twisted's Rapid Reset
  protection on them, which Twisted 26.10 and later have. ([#71](https://github.com/localstack/rolo/pull/71))
- The window of a gRPC call starts at HTTP/2's default 64 KiB, and grows only while its handler keeps up, as far as
  the connection's bandwidth-delay product needs, which the server estimates with PINGs like grpc-go does. A handler
  that doesn't read holds no more than 64 KiB of its call, and the other requests on the connection keep Twisted's
  windows. `GrpcStreamProxy` receives the upstream's responses the same way, and grows a call's windows by what the
  client, or the upstream, acknowledged: a call whose client acknowledges nothing holds no more than 64 KiB of the
  response in the proxy. ([#75](https://github.com/localstack/rolo/pull/75))
- `rolo.serving.SERVER_HEADER_PASSTHROUGH`: an application that sets this WSGI environ key while handling a request
  gets exactly its own `Server` headers in the response, instead of Twisted's.
  ([#72](https://github.com/localstack/rolo/pull/72))

### Changed

- A `Router` matches requests with the `GRPC` method, which gRPC calls have, only against rules that list `GRPC` in
  their methods: a rule without methods matches any HTTP method, but no gRPC call.
  ([#71](https://github.com/localstack/rolo/pull/71))
- **New `Router` invariant:** a router keeps a copy of its rules for gRPC calls, which `add`, `add_rule` and `remove`
  keep up to date. Change the rules only through these methods: changing `router.url_map` itself, or assigning a new
  map to it, leaves gRPC calls matching the old rules. ([#71](https://github.com/localstack/rolo/pull/71))

### Fixed

- Twisted's HTTP/2 connections stopped sending on all their streams when a client shrank its flow-control window
  while response data was queued. ([#73](https://github.com/localstack/rolo/pull/73))
