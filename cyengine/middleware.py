"""
Built-in middleware.

Order: the first one in app.use(...) is the outermost. Recommended:

    app.use(access_log(), cors(allow_origins=["https://example.com"]), recover)

access_log on the outside sees everything (incl. 404s and error handler responses);
cors goes outside recover, otherwise a 500 after an exception is sent without CORS
headers and the browser reports a CORS error instead of the real one.
"""

import logging
import re
from collections.abc import Iterable
from time import perf_counter

from cyengine.core._types import Request, Response
from cyengine.errors import HTTPError
from cyengine.handler import Handler, HandlerFunc, Middleware

log: logging.Logger = logging.getLogger("cyengine")


# ─── recover ─────────────────────────────────────────────────────────────────

def recover(next: Handler) -> Handler:
    """HTTPError -> response with its status; any other exception -> log + 500."""

    async def handle(request: Request) -> Response:
        try:
            return await next.handle(request)
        except HTTPError as exc:
            return exc.response(request)
        except Exception:
            log.exception("unhandled error in %s %s", request.method, request.path)
            return Response.text("Internal Server Error", status=500)

    return HandlerFunc(handle)


# ─── access log ──────────────────────────────────────────────────────────────

def _default_access_logger() -> logging.Logger:
    """The cyengine.access logger. If logging was never configured, prints to stderr."""
    lg = logging.getLogger("cyengine.access")
    if not lg.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
        lg.propagate = False
    return lg


def access_log(logger: logging.Logger | None = None, level: int = logging.INFO) -> Middleware:
    """
    One line per request:

        127.0.0.1 "GET /users/42?x=1" 200 25b 0.31ms

    An exception not handled further down the chain is logged as 500 and propagates.
    If the application has already configured logging (root handler), writes through it,
    otherwise to stderr.
    """
    lg = logger if logger is not None else _default_access_logger()

    def middleware(next: Handler) -> Handler:
        async def handle(request: Request) -> Response:
            start = perf_counter()
            try:
                response = await next.handle(request)
            except Exception:
                _emit(lg, level, request, 500, 0, start)
                raise
            _emit(lg, level, request, response.status, len(response.body), start)
            return response

        return HandlerFunc(handle)

    return middleware


def _emit(lg: logging.Logger, level: int, request: Request,
          status: int, size: int, start: float) -> None:
    if not lg.isEnabledFor(level):
        return
    client = request.client
    target = request.path
    if request.query_string:
        target += "?" + request.query_string.decode("latin-1")
    lg.log(level, '%s "%s %s" %d %db %.2fms',
           client[0] if client else "-", request.method, target,
           status, size, (perf_counter() - start) * 1000)


# ─── CORS ────────────────────────────────────────────────────────────────────

_DEFAULT_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")


def cors(allow_origins: Iterable[str] | None = None, *,
         allow_origin_regex: str | None = None,
         allow_methods: Iterable[str] = _DEFAULT_METHODS,
         allow_headers: Iterable[str] | None = None,
         expose_headers: Iterable[str] = (),
         allow_credentials: bool = False, max_age: int = 600) -> Middleware:
    """
    CORS.

    allow_origins      — exact origins ("https://example.com") or "*" for any.
                         Not set and no allow_origin_regex → "*".
    allow_origin_regex — regex that the whole Origin must match;
                         can be combined with the list (either way is accepted).
    allow_methods      — what to return on preflight in Access-Control-Allow-Methods.
    allow_headers      — list of allowed headers; None — allow everything
                         the browser asked for (echo of Access-Control-Request-Headers).
    expose_headers     — which response headers are accessible to client JS code.
    allow_credentials  — cookies / Authorization. With "*", the concrete Origin is
                         returned instead of the asterisk (the spec forbids "*").
    max_age            — how many seconds the browser caches a preflight.

    Preflight (OPTIONS + Origin + Access-Control-Request-Method) is answered here,
    without calling the handler. A disallowed Origin on preflight → 403.
    CORS headers are not added to regular requests without Origin or with a disallowed one.
    """
    if allow_origins is None:
        allow_origins = () if allow_origin_regex else ("*",)
    origins = set(allow_origins)
    wildcard = "*" in origins
    regex = re.compile(allow_origin_regex) if allow_origin_regex else None
    methods = ", ".join(allow_methods)
    headers_list = ", ".join(allow_headers) if allow_headers is not None else None
    expose = ", ".join(expose_headers)
    # ACAO depends on Origin, except in the "asterisk for everyone" case
    vary_origin = not (wildcard and not allow_credentials)

    def origin_allowed(origin: str) -> bool:
        return wildcard or origin in origins or (
            regex is not None and regex.fullmatch(origin) is not None)

    def origin_value(origin: str) -> str:
        return "*" if wildcard and not allow_credentials else origin

    def middleware(next: Handler) -> Handler:
        async def handle(request: Request) -> Response:
            origin = request.header("origin")
            if not origin:
                response = await next.handle(request)
                if vary_origin:
                    _add_vary(response, "Origin")
                return response

            allowed = origin_allowed(origin)

            if (request.method == "OPTIONS"
                    and request.header("access-control-request-method")):
                return _preflight(request, origin, allowed)

            response = await next.handle(request)
            if vary_origin:
                _add_vary(response, "Origin")
            if allowed:
                h = response.headers
                h["Access-Control-Allow-Origin"] = origin_value(origin)
                if allow_credentials:
                    h["Access-Control-Allow-Credentials"] = "true"
                if expose:
                    h["Access-Control-Expose-Headers"] = expose
            return response

        def _preflight(request: Request, origin: str, allowed: bool) -> Response:
            if not allowed:
                return HTTPError(403, "CORS origin not allowed").response(request)
            h = {
                "Access-Control-Allow-Origin": origin_value(origin),
                "Access-Control-Allow-Methods": methods,
                "Access-Control-Max-Age": str(max_age),
            }
            requested = request.header("access-control-request-headers")
            if headers_list is not None:
                h["Access-Control-Allow-Headers"] = headers_list
            elif requested:
                h["Access-Control-Allow-Headers"] = requested
            if allow_credentials:
                h["Access-Control-Allow-Credentials"] = "true"
            response = Response.empty(204, headers=h)
            _add_vary(response, "Origin, Access-Control-Request-Method, "
                                "Access-Control-Request-Headers")
            return response

        return HandlerFunc(handle)

    return middleware


def _add_vary(response: Response, value: str) -> None:
    """Append to Vary without overwriting what the handler set (key is case-insensitive)."""
    headers = response.headers
    for key in headers:
        if key.lower() == "vary":
            # Vary is expected to be a single string; a list value is not supported here
            existing: str = headers[key]  # type: ignore[assignment]
            missing = [v for v in value.split(", ")
                       if v.lower() not in {p.strip().lower() for p in existing.split(",")}]
            if missing:
                headers[key] = existing + ", " + ", ".join(missing)
            return
    headers["Vary"] = value
