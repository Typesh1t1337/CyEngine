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
from typing import Callable, Iterable, Protocol, runtime_checkable


@runtime_checkable
class Handler(Protocol):
    async def handle(self, request): ...


Middleware = Callable[[Handler], Handler]


class HandlerFunc:
    """Adapter: async function -> Handler. No extra await on the hot path."""

    __slots__ = ("handle",)

    def __init__(self, fn):
        self.handle = fn


def as_handler(obj) -> Handler:
    """Convert an object to a Handler. Fails at registration, not on a request."""
    handle = getattr(obj, "handle", None)
    if handle is not None and callable(handle):
        result, target = obj, handle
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
