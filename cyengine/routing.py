"""Route registration: the common interface of App and Group."""

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Self, TypeVar

from cyengine.handler import Handler, HandlerFunction, Middleware, as_handler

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
               handler: Handler | HandlerFunction) -> Self:
        """
        app.handle("GET", "/users/<int:id>", UserHandler(db))
        api.handle(["GET", "HEAD"], "/health", health)
        """
        h = as_handler(handler)
        if isinstance(methods, str):
            methods = [methods]
        self._add([m.upper() for m in methods], path, h)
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

    def route(self, path: str, methods: str | Iterable[str]) -> Callable[[_F], _F]:
        def decorator(func: _F) -> _F:
            self.handle(methods, path, func)
            return func
        return decorator

    def get(self, path: str) -> Callable[[_F], _F]:
        return self.route(path, ["GET"])

    def post(self, path: str) -> Callable[[_F], _F]:
        return self.route(path, ["POST"])

    def put(self, path: str) -> Callable[[_F], _F]:
        return self.route(path, ["PUT"])

    def delete(self, path: str) -> Callable[[_F], _F]:
        return self.route(path, ["DELETE"])

    def patch(self, path: str) -> Callable[[_F], _F]:
        return self.route(path, ["PATCH"])

    # implemented by App and Group

    def _add(self, methods: list[str], path: str, handler: Handler) -> None:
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

    def _add(self, methods: list[str], path: str, handler: Handler) -> None:
        full = join_path(self._prefix, path)
        for method in methods:
            self._app._routes.append((method, full, handler, self))

    def _group_context(self) -> "tuple[App, str, Group | None]":
        return self._app, self._prefix, self

    def __repr__(self) -> str:
        return f"<Group {self._prefix}>"
