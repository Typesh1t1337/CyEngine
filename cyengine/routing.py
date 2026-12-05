"""Route registration: the common interface of App and Group."""

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Self, TypeVar, Unpack

from cyengine.handler import Handler, HandlerFunction, Middleware, as_handler
from cyengine.openapi import DocArgs, RouteDoc

if TYPE_CHECKING:
    from cyengine.app import App

# decorators return the decorated function with its type unchanged
_F = TypeVar("_F", bound=HandlerFunction)


def join_path(prefix: str, path: str) -> str:
    """join_path("/api/", "/users/") -> "/api/users";  join_path("/api", "/") -> "/api"."""
    parts = [s for s in (prefix.strip("/"), path.strip("/")) if s]
    return "/" + "/".join(parts)


class Routes:
    """
    Mixin: handle / get / post / ... / use / group.
    A subclass defines `_middleware` (list), `_add()` and `_group_context()`.
    """

    _middleware: list[Middleware]

    def use(self, *middleware: Middleware) -> Self:
        """The first one passed is the outermost. Applies to all routes (including
        ones registered earlier — chains are built at startup)."""
        self._middleware.extend(middleware)
        return self

    def handle(self, methods: str | Iterable[str], path: str,
               handler: Handler | HandlerFunction, **doc: Unpack[DocArgs]) -> Self:
        """
        app.handle("GET", "/users/<int:id>", UserHandler(db))
        api.handle(["GET", "HEAD"], "/health", health)

        Keyword arguments only describe the route in the OpenAPI document
        (see cyengine.openapi.DocArgs); they are never checked against requests:

            api.handle("POST", "/users", create, request=UserIn, response=UserOut, status=201)
        """
        h = as_handler(handler)
        if isinstance(methods, str):
            methods = [methods]
        self._add([m.upper() for m in methods], path, h, RouteDoc.from_args(doc) if doc else None)
        return self

    def group(self, prefix: str, *middleware: Middleware) -> "Group":
        """
        Route group with a common prefix and its own middleware.

            api = app.group("/api/v1", auth)
            api.handle("GET", "/users/<int:id>", UserHandler(db))   # GET /api/v1/users/<id>
            admin = api.group("/admin", require_admin)               # nested

        Chain order: application middleware → parent groups → this group →
        error handlers → handler. 404/405 within the prefix go through application
        middleware only: until a route is chosen, it's unknown which group they belong to.
        """
        if not isinstance(prefix, str) or (prefix not in ("", "/") and not prefix.startswith("/")):
            raise ValueError(f'group prefix must start with "/", got {prefix!r}')
        app, base, parent = self._group_context()
        return Group(app, join_path(base, prefix), parent, list(middleware))

    # sugar for function handlers: @app.get("/path")

    def route(self, path: str, methods: str | Iterable[str],
              **doc: Unpack[DocArgs]) -> Callable[[_F], _F]:
        RouteDoc.from_args(doc)      # a typo in a keyword fails here, not at the decorator call
        def decorator(func: _F) -> _F:
            self.handle(methods, path, func, **doc)
            return func
        return decorator

    def get(self, path: str, **doc: Unpack[DocArgs]) -> Callable[[_F], _F]:
        return self.route(path, ["GET"], **doc)

    def post(self, path: str, **doc: Unpack[DocArgs]) -> Callable[[_F], _F]:
        return self.route(path, ["POST"], **doc)

    def put(self, path: str, **doc: Unpack[DocArgs]) -> Callable[[_F], _F]:
        return self.route(path, ["PUT"], **doc)

    def delete(self, path: str, **doc: Unpack[DocArgs]) -> Callable[[_F], _F]:
        return self.route(path, ["DELETE"], **doc)

    def patch(self, path: str, **doc: Unpack[DocArgs]) -> Callable[[_F], _F]:
        return self.route(path, ["PATCH"], **doc)

    # implemented by App and Group

    def _add(self, methods: list[str], path: str, handler: Handler,
             doc: RouteDoc | None = None) -> None:
        raise NotImplementedError

    def _group_context(self) -> "tuple[App, str, Group | None]":
        raise NotImplementedError


class Group(Routes):
    """Routes under a common prefix. Created via app.group(...) / group.group(...)."""

    def __init__(self, app: "App", prefix: str, parent: "Group | None",
                 middleware: list[Middleware]) -> None:
        self._app = app
        self._prefix = prefix
        self._parent = parent
        self._middleware = middleware

    def _all_middleware(self) -> list[Middleware]:
        """Outside in: parent groups first, then this one."""
        outer = self._parent._all_middleware() if self._parent is not None else []
        return outer + self._middleware

    def _add(self, methods: list[str], path: str, handler: Handler,
             doc: RouteDoc | None = None) -> None:
        full = join_path(self._prefix, path)
        for method in methods:
            self._app._routes.append((method, full, handler, self))
            if doc is not None:
                self._app._docs[(method, full)] = doc

    def _group_context(self) -> "tuple[App, str, Group | None]":
        return self._app, self._prefix, self

    def __repr__(self) -> str:
        return f"<Group {self._prefix}>"
