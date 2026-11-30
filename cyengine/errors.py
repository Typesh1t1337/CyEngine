"""
HTTP errors: raise one from a handler — the framework turns it into a response.

    async def handle(self, request):
        user = await self.db.get(request.path_params["id"])
        if user is None:
            raise NotFound("user not found")
        ...

The response body is JSON `{"error": <detail>}`; if the client asks for text/plain
(and doesn't ask for application/json) — plain text.
"""

import inspect
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus
from typing import Any, TypeVar

import orjson

from cyengine.core._types import CyEngineError, Request, Response
from cyengine.handler import Handler, HandlerFunc

_E = TypeVar("_E", bound=Exception)
_HeadersArg = Mapping[str, str | list[str]]

# `async def f(request, exc) -> Response`; generic in the exception type: ErrorHandlerFunc[MyError]
ErrorHandlerFunc = Callable[[Request, _E], Awaitable[Response]]


class HTTPError(CyEngineError):
    """
    Base HTTP error.

        raise HTTPError(418, "I'm a teapot")
        raise HTTPError(429, {"retry_after": 5}, headers={"Retry-After": "5"})

    detail — a string or any JSON-serializable object;
    defaults to the standard status phrase.
    """

    status: int
    detail: Any
    headers: dict[str, str | list[str]]

    def __init__(self, status: int, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        if not 400 <= status <= 599:
            raise ValueError(f"HTTPError status must be 4xx or 5xx, got {status}")
        if detail is None:
            detail = _phrase(status)
        super().__init__(f"{status} {detail}")
        self.status = status
        self.detail = detail
        self.headers = dict(headers) if headers else {}

    def response(self, request: Request | None = None) -> Response:
        """Build a Response; the body format is chosen by the Accept header."""
        headers = dict(self.headers)
        if _wants_text(request):
            text = self.detail if isinstance(self.detail, str) \
                else orjson.dumps(self.detail).decode()
            return Response.text(text, status=self.status, headers=headers)
        return Response.json({"error": self.detail}, status=self.status, headers=headers)


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Error"


def _wants_text(request: Request | None) -> bool:
    if request is None:
        return False
    accept = request.header("accept")
    return "text/plain" in accept and "application/json" not in accept


class BadRequest(HTTPError):
    def __init__(self, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        super().__init__(400, detail, headers=headers)


class Unauthorized(HTTPError):
    def __init__(self, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        super().__init__(401, detail, headers=headers)


class Forbidden(HTTPError):
    def __init__(self, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        super().__init__(403, detail, headers=headers)


class NotFound(HTTPError):
    def __init__(self, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        super().__init__(404, detail, headers=headers)


class Conflict(HTTPError):
    def __init__(self, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        super().__init__(409, detail, headers=headers)


class UnprocessableEntity(HTTPError):
    def __init__(self, detail: object = None, *,
                 headers: _HeadersArg | None = None) -> None:
        super().__init__(422, detail, headers=headers)


class RequestValidationError(HTTPError):
    """
    422: input failed pydantic validation (request.parse / request.parse_query).
    detail — a list [{"type", "loc", "msg", "input"}, ...]; loc starts with
    the source: ("body", "age"). The format can be replaced via app.error_handler.
    """

    errors: list[dict[str, Any]]

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__(422, errors)
        self.errors = errors


# ─── Error handlers ──────────────────────────────────────────────────────────

async def _http_error_handler(request: Request, exc: HTTPError) -> Response:
    return exc.response(request)


class ErrorHandlers:
    """
    Registry "exception type → function". Function: `async def f(request, exc) -> Response`.

    The most specific registered type is chosen (by the exception's MRO).
    By default only HTTPError → exc.response(request) is registered;
    it can be overridden. An exception without a handler propagates further
    (to recover / the protocol → 500).
    """

    def __init__(self) -> None:
        # each function accepts its own key's exception type, hence Any
        self._map: dict[type, ErrorHandlerFunc[Any]] = {HTTPError: _http_error_handler}

    def add(self, exc_type: type[_E], fn: ErrorHandlerFunc[_E]) -> None:
        if not (isinstance(exc_type, type) and issubclass(exc_type, Exception)):
            raise TypeError(f"error_handler: {exc_type!r} is not an Exception subclass")
        call = fn if inspect.isfunction(fn) or inspect.ismethod(fn) else getattr(fn, "__call__", None)
        if not callable(fn) or not inspect.iscoroutinefunction(call):
            raise TypeError(
                f"error handler {fn!r} must be async: `async def f(request, exc) -> Response`"
            )
        self._map[exc_type] = fn

    def find(self, exc: BaseException) -> ErrorHandlerFunc[Any] | None:
        for cls in type(exc).__mro__:
            fn = self._map.get(cls)
            if fn is not None:
                return fn
        return None

    def wrap(self, handler: Handler) -> HandlerFunc:
        """Wrap a Handler: exception → response. Applied closest to the handler,
        so middleware sees a ready-made Response."""
        find = self.find

        async def handle(request: Request) -> Response:
            try:
                return await handler.handle(request)
            except Exception as exc:
                fn = find(exc)
                if fn is None:
                    raise
                return await fn(request, exc)

        return HandlerFunc(handle)
