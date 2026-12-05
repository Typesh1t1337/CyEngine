import asyncio
from collections.abc import Callable
from typing import Any, Self, TypeVar, overload

from cyengine.core._router import Router
from cyengine.core._protocol import HttpProtocol
from cyengine.handler import Handler, HandlerFunc, HandlerFunction, Middleware, chain
from cyengine.routing import Group, Routes
from cyengine.limits import Limits
from cyengine.openapi import OpenAPI, RouteDoc, build_openapi, redoc_html, swagger_html
from cyengine.core._types import Request, Response
from cyengine.errors import ErrorHandlerFunc, ErrorHandlers, HTTPError, NotFound

from cyengine import server as _server

_E = TypeVar("_E", bound=Exception)
_ErrorF = TypeVar("_ErrorF", bound=ErrorHandlerFunc[Any])


class App(Routes):
    """
    Registration of handlers and middleware + startup. Dependencies live in main():

        async def main():
            db = await Database.connect(dsn)
            try:
                app = App()
                app.use(recover)
                app.handle("GET", "/users/<int:id>", UserHandler(db))
                await app.serve(port=8000)
            finally:
                await db.close()
    """

    def __init__(self, limits: Limits | None = None, openapi: OpenAPI | None = None) -> None:
        """openapi: turns on the generated document and its pages (see cyengine.openapi)."""
        self._limits = limits if limits is not None else Limits()
        self.openapi_config = openapi
        self._docs: dict[tuple[str, str], RouteDoc] = {}   # (method, full path) → metadata
        self._routes: list[tuple[str, str, Handler, Group | None]] = []  # (method, full path, …)
        self._middleware: list[Middleware] = []
        self._errors = ErrorHandlers()
        self._router: Router | None = None             # built in serve()
        self._h404: HandlerFunction | None = None      # 404/405 handlers, also built in serve()
        self._h405: HandlerFunction | None = None
        self._tasks: dict[asyncio.Task[None], float] = {}  # request task → deadline (0 — none)
        self._timed_out: set[asyncio.Task[Any]] = set()    # cancelled due to handler_timeout
        self._protocols: set[HttpProtocol] = set()         # open connections

    # ── registration ─────────────────────────────────────────────────────────

    def _add(self, methods: list[str], path: str, handler: Handler,
             doc: RouteDoc | None = None) -> None:
        for method in methods:
            self._routes.append((method, path, handler, None))
            if doc is not None:
                self._docs[(method, path)] = doc

    def _group_context(self) -> tuple["App", str, Group | None]:
        return self, "", None

    @overload
    def error_handler(self, exc_type: type[_E], fn: ErrorHandlerFunc[_E]) -> Self: ...
    @overload
    def error_handler(self, exc_type: type[Exception],
                      fn: None = None) -> Callable[[_ErrorF], _ErrorF]: ...

    def error_handler(self, exc_type: type[Exception],
                      fn: ErrorHandlerFunc[Any] | None = None) -> Any:
        """
        What to return to the client if a handler raises an exception of this type.

            async def not_found(request, exc):
                return Response.json({"error": str(exc)}, status=404)

            app.error_handler(UserNotFound, not_found)

            @app.error_handler(ValidationError)      # decorator
            async def invalid(request, exc): ...

        Applies to subclasses too; the most specific type wins.
        error_handler(Exception, fn) — catch everything else instead of a 500.
        """
        if fn is not None:
            self._errors.add(exc_type, fn)
            return self

        def decorator(func: _ErrorF) -> _ErrorF:
            self._errors.add(exc_type, func)
            return func
        return decorator

    # ── OpenAPI ──────────────────────────────────────────────────────────────

    def openapi(self) -> dict[str, Any]:
        """The OpenAPI document for the routes registered so far (built on every call).
        Works without `App(openapi=...)` too: defaults are used and no routes are served."""
        config = self.openapi_config or OpenAPI()
        return build_openapi(config, [(m, p, h) for m, p, h, _ in self._routes], self._docs)

    def _openapi_routes(self) -> list[tuple[str, str, Handler, Group | None]]:
        """Document and UI pages, generated once at startup. They are not part of the document."""
        config = self.openapi_config
        if config is None or config.openapi_url is None:
            return []
        spec = Response.json(self.openapi()).body
        routes: list[tuple[str, str, Handler, Group | None]] = []

        async def document(request: Request) -> Response:
            return Response(spec, headers={"Content-Type": "application/json"})
        routes.append(("GET", config.openapi_url, HandlerFunc(document), None))

        for url, render in ((config.docs_url, swagger_html), (config.redoc_url, redoc_html)):
            if url is None:
                continue
            page = render(config.title, config.openapi_url).encode()

            async def ui(request: Request, page: bytes = page) -> Response:
                return Response(page, headers={"Content-Type": "text/html; charset=utf-8"})
            routes.append(("GET", url, HandlerFunc(ui), None))
        return routes

    # ── startup ──────────────────────────────────────────────────────────────

    def _build_router(self) -> Router:
        """Middleware chains are built once, at startup."""
        router = Router()
        all_routes = [*self._routes, *self._openapi_routes()]
        for method, path, handler, group in all_routes:
            mw = [*self._middleware, *(group._all_middleware() if group else ())]
            router.add(method, path, chain(self._errors.wrap(handler), mw).handle)

        # OPTIONS: if a path has no handler of its own — automatic 204 + Allow response.
        # It goes through the same chain (incl. group middleware), so CORS etc. can see it.
        async def options(request: Request) -> Response:
            allow = ", ".join(router.allowed(request.path))
            return Response.empty(204, headers={"Allow": allow})

        options_wrapped = self._errors.wrap(HandlerFunc(options))
        auto_cache: dict[tuple[int, ...], HandlerFunction] = {}  # one chain per set of middleware
        by_path: dict[str, list[Any]] = {}   # path → [methods, group]
        for method, path, _, group in all_routes:
            entry = by_path.setdefault(path, [set(), group])
            entry[0].add(method)
        for path, (methods, group) in by_path.items():
            if "OPTIONS" in methods:
                continue
            mw = [*self._middleware, *(group._all_middleware() if group else ())]
            key = tuple(id(m) for m in mw)
            if key not in auto_cache:
                auto_cache[key] = chain(options_wrapped, mw).handle
            router.add("OPTIONS", path, auto_cache[key])

        # 404/405 are handlers like any other: middleware and error handlers apply to them
        async def not_found(request: Request) -> Response:
            raise NotFound()

        async def method_not_allowed(request: Request) -> Response:
            allow = ", ".join(router.allowed(request.path))
            raise HTTPError(405, headers={"Allow": allow})

        for name, fn in (("_h404", not_found), ("_h405", method_not_allowed)):
            wrapped = self._errors.wrap(HandlerFunc(fn))
            setattr(self, name, chain(wrapped, self._middleware).handle)
        return router

    def _make_protocol(self, loop: asyncio.AbstractEventLoop) -> HttpProtocol:
        # serve() builds the router before the first connection is accepted
        return HttpProtocol(self._router, self, loop)  # type: ignore[arg-type]

    async def serve(self, host: str = "0.0.0.0", port: int = 8000,
                    grace: float = 10.0) -> None:
        """Blocks until SIGINT/SIGTERM, then waits for in-flight requests."""
        await _server.serve(self, host, port, grace=grace)

    def run(self, host: str = "0.0.0.0", port: int = 8000) -> None:
        """Sync version of serve() — for applications with nothing to close."""
        _server.run(self, host=host, port=port)


__all__ = ["App"]
