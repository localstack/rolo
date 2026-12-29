import functools
import threading
import typing as t
from typing import overload

from werkzeug import Request, Response
from werkzeug.routing import BaseConverter, Map, MapAdapter, Rule, RuleFactory

from rolo.grpc.protocol import GRPC_METHOD
from rolo.request import get_raw_path

from .converter import PortConverter, RegexConverter
from .rules import RuleAdapter, _RouteEndpoint, _RuleAttributes

if t.TYPE_CHECKING:
    from _typeshed.wsgi import WSGIApplication

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE")

OPT_IN_METHODS = frozenset({GRPC_METHOD})
"""Request methods that only match rules that list them in their methods. A rule without methods matches any
method, but an endpoint that doesn't know gRPC must never receive a gRPC call (``GRPC``)."""

E = t.TypeVar("E")
RequestArguments = t.Mapping[str, t.Any]


class Dispatcher(t.Protocol[E]):
    """
    A Dispatcher is called when a URL route matches a request. The dispatcher is responsible for appropriately
    creating a Response from the incoming Request and the matching endpoint.
    """

    def __call__(self, request: Request, endpoint: E, args: RequestArguments) -> Response:
        """
        Dispatch the HTTP Request.

        :param request: the incoming HTTP request
        :param endpoint: the endpoint that matched the URL rule
        :param args: the request arguments extracted from the URL rule
        :return: an HTTP Response
        """
        pass


def route(
    path: str, host: t.Optional[str] = None, methods: t.Optional[t.Iterable[str]] = None, **kwargs
) -> t.Callable[[E], list[_RouteEndpoint]]:
    """
    Decorator that indicates that the given function is a Router Rule.

    :param path: the path pattern to match
    :param host: an optional host matching pattern. if not pattern is given, the rule matches any host
    :param methods: the allowed HTTP methods for this rule
    :param kwargs: any other argument that can be passed to ``werkzeug.routing.Rule``
    :return: the function endpoint wrapped as a ``_RouteEndpoint``
    """

    def wrapper(fn: E):
        if hasattr(fn, "rule_attributes"):
            route_marker = fn
        else:

            @functools.wraps(fn)
            def route_marker(*args, **kwargs):
                return fn(*args, **kwargs)

            route_marker.rule_attributes = []

        route_marker.rule_attributes.append(_RuleAttributes(path, host, methods, kwargs))

        return route_marker

    return wrapper


def call_endpoint(
    request: Request,
    endpoint: t.Callable[[Request, RequestArguments], Response],
    args: RequestArguments,
) -> Response:
    """
    A Dispatcher that treats the matching endpoint as a callable and invokes it with the Request and request arguments.
    """
    return endpoint(request, args)


def _clone_map_without_rules(old: Map) -> Map:
    return Map(
        default_subdomain=old.default_subdomain,
        strict_slashes=old.strict_slashes,
        merge_slashes=old.merge_slashes,
        redirect_defaults=old.redirect_defaults,
        converters=old.converters,
        sort_parameters=old.sort_parameters,
        sort_key=old.sort_key,
        host_matching=old.host_matching,
    )


def _lists_method(rule: Rule, method: str) -> bool:
    """Whether the rule lists the method in its methods. A rule without methods lists none."""
    return rule.methods is not None and method in rule.methods


def _build_opt_in_map(url_map: Map, method: str) -> Map:
    """Creates a copy of the URL map with fresh unbound copies of only the rules that list the given method."""
    opt_in_map = _clone_map_without_rules(url_map)
    for rule in url_map.iter_rules():
        if _lists_method(rule, method):
            opt_in_map.add(rule.empty())
    return opt_in_map


def _clone_map_with_rules(old: Map) -> Map:
    """
    Creates a new copy of the existing map, with fresh unbound copies of all its containing rules.

    :param old: the map to copy
    :return: a new instance of the map
    """
    new = _clone_map_without_rules(old)

    for old_rule in old.iter_rules():
        new.add(old_rule.empty())

    return new


class Router(t.Generic[E]):
    """
    A Router is a wrapper around werkzeug's routing Map, that adds convenience methods and additional dispatching
    logic via the ``Dispatcher`` Protocol.
    """

    default_converters: dict[str, t.Type[BaseConverter]] = {
        "regex": RegexConverter,
        "port": PortConverter,
    }

    url_map: Map
    """The rules of the router. Change them only through ``add``, ``add_rule`` and ``remove``, which also keep the
    router's copy of the rules for gRPC calls up to date (see ``bind``): after a change to the map itself, or a new map
    assigned to it, gRPC calls would still match the old rules."""

    dispatcher: Dispatcher[E]

    def __init__(
        self,
        dispatcher: Dispatcher[E] = None,
        converters: t.Mapping[str, t.Type[BaseConverter]] = None,
    ):
        """
        Create a new Router that dispatches requests based on rules to endpoints (methods). How endpoints are invoked
        is controlled by dispatchers.

        The default dispatcher ``call_endpoint`` invokes the endpoint with the request and the arguments extracted from
        the URL, and expects a ``Response`` object in return::

            @route("/greet/<name>")
            def handler(request: Request, args: dict[str, Any]) -> Response:
                name = args["name"]  # if called with ``/greet/foo`` will contain "foo"
                return Response(f"hello {name}", 200)

        If you want a flask-style dispatching, you can use ``handler_dispatcher()`` as dispatcher. This would be
        equivalent to above::

            @route("/greet/<name>")
            def handler(request: Request, name: string) -> Response:
                return f"hello {name}"

        :param dispatcher: The dispatcher to use, the default is ``call_endpoint``.
        :param converters: Werkzeug converters convert URL patterns to endpoint arguments. Default converters defined
            in ``default_converters`` will always be added.
        """
        if converters is None:
            converters = dict(self.default_converters)
        else:
            converters = {**self.default_converters, **converters}

        self.url_map = Map(
            host_matching=True,
            strict_slashes=False,
            converters=converters,
            redirect_defaults=False,
        )
        self.dispatcher = dispatcher or call_endpoint
        self._mutex = threading.RLock()
        self._opt_in_maps: dict[str, Map] = {
            method: _build_opt_in_map(self.url_map, method) for method in OPT_IN_METHODS
        }
        """The copies of the URL map with only the rules that list a method of ``OPT_IN_METHODS``, by method. They're
        kept up to date by ``add``, ``add_rule`` and ``remove``, so the URL map must not be changed any other way."""

    @overload
    def add(
        self,
        path: str,
        endpoint: E,
        host: t.Optional[str] = None,
        methods: t.Optional[t.Iterable[str]] = None,
        **kwargs,
    ) -> Rule:
        """
        Creates a new Rule from the given parameters and adds it to the URL Map.

        TODO: many callers still expect ``add`` to return a single rule rather than a list, but it would be better to
         homogenize the API and make every method return a list.

        :param path: the path pattern to match. This path rule, in contrast to the default behavior of Werkzeug, will be
                        matched against the raw / original (potentially URL-encoded) path.
        :param endpoint: the endpoint to invoke
        :param host: an optional host matching pattern. if not pattern is given, the rule matches any host
        :param methods: the allowed HTTP verbs for this rule
        :param kwargs: any other argument that can be passed to ``werkzeug.routing.Rule``
        :return: the rule that was created
        """
        ...

    @overload
    def add(
        self,
        path: str,
        endpoint: t.Callable[[Request, ...], Response],
        host: t.Optional[str] = None,
        methods: t.Optional[t.Iterable[str]] = None,
        **kwargs,
    ) -> Rule:
        """
        Creates a new Rule from the given parameters and adds it to the URL Map.

        TODO: many callers still expect ``add`` to return a single rule rather than a list, but it would be better to
         homogenize the API and make every method return a list.

        :param path: the path pattern to match. This path rule, in contrast to the default behavior of Werkzeug, will be
                        matched against the raw / original (potentially URL-encoded) path.
        :param endpoint: the function to invoke
        :param host: an optional host matching pattern. if not pattern is given, the rule matches any host
        :param methods: the allowed HTTP verbs for this rule
        :param kwargs: any other argument that can be passed to ``werkzeug.routing.Rule``
        :return: the rule that was created
        """
        ...

    @overload
    def add(self, fn: _RouteEndpoint) -> list[Rule]:
        """
        Adds a RouteEndpoint (typically a function decorated with ``@route``) as a rule to the router.

        :param fn: the RouteEndpoint function
        :return: the rules that were added. for this operation, only one rule will be in the list
        """
        ...

    @overload
    def add(self, rule_factory: RuleFactory) -> list[Rule]:
        """
        Adds a ``Rule`` or the rules created by a ``RuleFactory`` to the given router. It passes the rules down to
        the underlying Werkzeug ``Map``, but also returns the created Rules.

        :param rule_factory: a `Rule` or ``RuleFactory`
        :return: the rules that were added
        """
        ...

    @overload
    def add(self, obj: t.Any) -> list[Rule]:
        """
        Scans the given object for members that can be used as a `RouteEndpoint` and adds them to the router.

        :param obj: the object to scan
        :return: the rules that were added
        """
        ...

    @overload
    def add(self, routes: list[t.Union[_RouteEndpoint, RuleFactory, t.Any]]) -> list[Rule]:
        """
        Add multiple routes or rules to the router at once.

        :param routes: the objects to add as routes
        :return: the rules that were added
        """
        ...

    def add(self, *args, **kwargs) -> t.Union[Rule, list[Rule]]:
        """
        Creates a ``RuleAdapter`` and adds the generated rules to the router's Map.
        """
        rules = self._add_rules(RuleAdapter(*args, **kwargs))

        if "path" in kwargs or isinstance(args[0], str):
            return rules[0]

        return rules

    def _add_rules(self, rule_factory: RuleFactory) -> list[Rule]:
        """
        Thread safe version of Werkzeug's ``Map.add``.

        :param rule_factory: the rule to add
        """
        with self._mutex:
            new = _clone_map_with_rules(self.url_map)

            # instantiate, modify, and collect rules
            rules = []
            for rule in rule_factory.get_rules(new):
                rules.append(rule)

                if rule.host is None and new.host_matching:
                    # this creates a "match any" rule, and will put the value of the host
                    # into the variable "__host__"
                    rule.host = "<__host__>"

            for rule in rules:
                new.add(rule)

            self.url_map = new
            self._update_opt_in_maps(new, rules)

            return rules

    def add_rule(self, rule: RuleFactory):
        """
        Thread safe version of Werkzeug's ``Map.add``. This can be used as low-level method to pass a rule directly
        to the Werkzeug URL map without any manipulation or manual creation of the rule, which ``add`` does. Like
        ``remove``, the method actually clones and replaces the underlying URL Map, to guarantee thread safety with
        ``dispatch``. Adding rules is therefore a relatively expensive operation.

        :param rule: the rule to add
        """
        with self._mutex:
            new = _clone_map_with_rules(self.url_map)
            new.add(rule)
            self.url_map = new
            # the factory's rules aren't known here
            self._update_opt_in_maps(new, None)

    def remove(self, rules: t.Union[Rule, t.Iterable[Rule]]):
        """
        Removes a single Rule from the Router.

        **Caveat**: This is an expensive operation. Removing rules from a URL Map is intentionally not supported by
        werkzeug due to issues with thread safety, see https://github.com/pallets/werkzeug/issues/796, and because
        using a lock in ``match`` would be too expensive. However, some services that use Routers for routing
        internal resources need to be able to remove rules when those resources are removed. So to remove rules we
        create a new Map without that rule. This will not prevent the rules from dispatching until the Map has been
        completely constructed.

        :param rules: the Rule or rules to remove that were previously returned by ``add``.
        """
        if isinstance(rules, Rule):
            self._remove_rules([rules])
        else:
            self._remove_rules(rules)

    def _remove_rules(self, rules: t.Iterable[Rule]):
        """
        Removes a set of Rules from the Router.

        **Caveat**: This is an expensive operation. Removing rules from a URL Map is intentionally not supported by
        werkzeug due to issues with thread safety, see https://github.com/pallets/werkzeug/issues/796, and because
        using a lock in ``match`` would be too expensive. However, some services that use Routers for routing
        internal resources need to be able to remove rules when those resources are removed. So to remove rules we
        create a new Map without that rule. This will not prevent the rules from dispatching until the Map has been
        completely constructed.

        :param rules: the list of Rule objects to remove that were previously returned by ``add``.
        """
        with self._mutex:
            old = self.url_map

            # Rule equality only compares the URL trace, so it also matches rules
            # owned by other endpoints. Constructor arguments survive empty() cloning
            # and retain endpoint, method, host, and subclass-specific distinctions.
            def identity(rule):
                return rule.rule, rule.get_empty_kwargs()

            requested = [identity(rule) for rule in rules]
            existing = [identity(rule) for rule in old.iter_rules()]
            for key in requested:
                if key not in existing:
                    raise KeyError("no such rule")

            # collect all old rules that are not in the set of rules to remove
            new = _clone_map_without_rules(old)

            for old_rule in old.iter_rules():
                if identity(old_rule) in requested:
                    continue

                new.add(old_rule.empty())
            self.url_map = new
            self._update_opt_in_maps(new, rules)

    def dispatch(self, request: Request) -> Response:
        """
        Does the entire dispatching roundtrip, from matching the request to endpoints, and then invoking the endpoint
        using the configured dispatcher of the router. For more information on the matching behavior,
        see ``werkzeug.routing.MapAdapter.match()``.

        :param request: the HTTP request
        :return: the HTTP response
        """
        matcher = self.bind(request)
        # Match on the _raw_ path to ensure that converters (like "path") can extract the raw path.
        # f.e. router.add(/<path:path>, ProxyHandler(...))
        # If we would use the - already url-decoded - request.path here, a handler would not be able to access
        # the original (potentially URL-encoded) path.
        # As a consequence, rules need to match on URL-encoded URLs (f.e. use '%20' instead of ' ').
        handler, args = matcher.match(get_raw_path(request), method=request.method)
        args.pop("__host__", None)
        return self.dispatcher(request, handler, args)

    def bind(self, request: Request) -> MapAdapter:
        """
        Binds the URL map to the host of the request, to match the request against the rules of the router. Requests
        with a method of ``OPT_IN_METHODS``, like gRPC calls, are matched only against the rules that list the method:
        a rule without methods matches any HTTP method, but no gRPC call. Use this instead of ``url_map.bind`` to match
        requests outside ``dispatch``.

        :param request: the request to match
        :return: a ``MapAdapter`` to match the request with
        """
        if request.method in OPT_IN_METHODS:
            url_map = self._opt_in_maps[request.method]
        else:
            url_map = self.url_map
        return url_map.bind(server_name=request.host)

    def _update_opt_in_maps(self, new: Map, changed: t.Optional[list[Rule]]):
        """
        Updates the copies of the URL map for ``OPT_IN_METHODS`` after rules were added or removed. A copy is built
        again only if one of the changed rules lists its method, otherwise the current copy is still correct. Called
        with the mutex held, after the URL map was replaced.

        :param new: the URL map after the change
        :param changed: the rules that were added or removed, or ``None`` if they're not known
        """
        for method in OPT_IN_METHODS:
            if changed is None or any(_lists_method(rule, method) for rule in changed):
                self._opt_in_maps[method] = _build_opt_in_map(new, method)

    def route(
        self,
        path: str,
        host: t.Optional[str] = None,
        methods: t.Optional[t.Iterable[str]] = None,
        **kwargs,
    ) -> t.Callable[[E], _RouteEndpoint]:
        """
        Returns a ``route`` decorator and immediately adds it to the router instance. This effectively mimics flask's
        ``@app.route``.

        :param path: the path pattern to match
        :param host: an optional host matching pattern. if not pattern is given, the rule matches any host
        :param methods: the allowed HTTP verbs for this rule
        :param kwargs: any other argument that can be passed to ``werkzeug.routing.Rule``
        :return: the function endpoint wrapped as a ``_RouteEndpoint``
        """

        def wrapper(fn):
            r = route(path, host, methods, **kwargs)
            fn = r(fn)
            self.add(fn)
            return fn

        return wrapper

    def wsgi(self) -> "WSGIApplication":
        """
        Returns this router as a WSGI compatible interface. This can be used to conveniently serve a Router instance
        through a WSGI server, for instance werkzeug's dev server::

            from werkzeug.serving import run_simple

            from rolo import Router
            from rolo.dispatcher import handler_dispatcher

            router = Router(dispatcher=handler_dispatcher())
            run_simple("localhost", 5000, router.wsgi())

        :return: a WSGI callable that invokes this router
        """
        return Request.application(self.dispatch)
