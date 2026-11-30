"""
The handler contract — what the framework works with.

    class UserHandler:
        def __init__(self, db):
            self.db = db

        async def handle(self, request: Request) -> Response:
            user = await self.db.get(request.path_params["id"])
            return Response.json(user)

A plain `async def f(request) -> Response` works too —
the framework wraps it in HandlerFunc (like http.HandlerFunc in Go).

Middleware is a function Handler -> Handler:

    def timing(next):
        async def handle(request):
            t = time.perf_counter()
            resp = await next.handle(request)
            resp.headers["X-Time"] = str(time.perf_counter() - t)
            return resp
        return HandlerFunc(handle)
"""

import inspect
from collections.abc import Awaitable, Callable, Iterable
from typing import Protocol, runtime_checkable

from cyengine.core._types import Request, Response


@runtime_checkable
class Handler(Protocol):
    # `def` returning Awaitable matches `async def` implementations; positional-only,
    # because the framework passes the request positionally (any parameter name fits)
    def handle(self, request: Request, /) -> Awaitable[Response]: ...


Middleware = Callable[[Handler], Handler]

# a plain `async def f(request) -> Response`
HandlerFunction = Callable[[Request], Awaitable[Response]]


class _BoundHandle(Protocol):
    def __call__(self, request: Request, /) -> Awaitable[Response]: ...


class HandlerFunc:
    """Adapter: async function -> Handler. No extra await on the hot path."""

    __slots__ = ("handle",)

    def __init__(self, fn: HandlerFunction) -> None:
        # a callback protocol, not Callable: pyright would bind a Callable attribute
        # declared in __slots__ as a method and reject HandlerFunc as a Handler
        self.handle: _BoundHandle = fn


def as_handler(obj: Handler | HandlerFunction) -> Handler:
    """Convert an object to a Handler. Fails at registration, not on a request."""
    handle = getattr(obj, "handle", None)
    result: Handler
    target: object
    if handle is not None and callable(handle):
        # a callable `handle` attribute is what makes obj a Handler; checkers can't infer that
        result, target = obj, handle  # type: ignore[assignment]
    elif callable(obj):
        result, target = HandlerFunc(obj), obj
    else:
        raise TypeError(
            f"{obj!r} is not a handler: expected an object with "
            f"`async def handle(request)` or an async function"
        )

    if not inspect.iscoroutinefunction(target):
        raise TypeError(f"handler {obj!r} must be async (`async def handle(request)`)")
    return result


def chain(handler: Handler, middleware: Iterable[Middleware]) -> Handler:
    """Wrap handler in middleware. The first in the list is the outermost."""
    for mw in reversed(list(middleware)):
        handler = as_handler(mw(handler))
    return handler
