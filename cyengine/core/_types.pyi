import asyncio
from datetime import datetime
from typing import Any, Self, TypeAlias, TypeVar, overload

from cyengine.app import App

_T = TypeVar("_T")

# dict is invariant, so every common spelling of a headers dict is listed separately
_HeadersArg: TypeAlias = dict[str, str] | dict[str, list[str]] | dict[str, str | list[str]]

class CyEngineError(Exception):
    """Base class for all framework errors."""

class RouterNotFound(CyEngineError):
    method: str
    path: str
    def __init__(self, method: str, path: str) -> None: ...

class MethodNotAllowed(CyEngineError):
    method: str
    path: str
    def __init__(self, method: str, path: str) -> None: ...

def date_header() -> bytes:
    """`Date: ...\\r\\n` line; formatted once per second, not for every response."""

class Request:
    """HTTP request."""

    method: str
    path: str
    query_string: bytes
    headers: dict[str, str]
    """Names are lowercased."""
    path_params: dict[str, Any]
    """Typed by the router."""

    # protocol infrastructure, used by cyengine.core._protocol
    _body: bytes | bytearray
    _app: App | None
    _transport: asyncio.Transport | None

    def __init__(self) -> None: ...
    def header(self, name: str, default: str = "") -> str:
        """Get a header by name (case-insensitive)."""

    @property
    def query(self) -> dict[str, str]:
        """
        Lazy query string parsing.
        /users?page=2&limit=10 → {"page": "2", "limit": "10"}
        """

    @property
    def cookies(self) -> dict[str, str]:
        """Request cookies: {"name": "value"}. Parsed on first access."""

    @property
    def client(self) -> tuple[str, int] | tuple[str, int, int, int] | None:
        """
        Client address: (host, port), or (host, port, flowinfo, scope_id) for IPv6;
        None if the connection is already closed.
        """

    @property
    def state(self) -> dict[str, Any]:
        """
        Arbitrary per-request data — for passing from middleware to the handler.

            request.state["user"] = user        # in middleware
            user = request.state["user"]        # in the handler
        """

    def body(self) -> bytes:
        """Raw request body."""

    def json(self) -> Any:
        """
        Deserialize the body as JSON with orjson.
        Invalid or empty JSON → BadRequest (400).
        """

    @overload
    def parse(self, model: type[_T]) -> _T:
        """
        Body (JSON) → instance of a pydantic model (or of any type TypeAdapter
        understands: list[Model], dict[str, int]).
        On failure → RequestValidationError (422).

            user = request.parse(CreateUser)
        """

    @overload
    def parse(self, model: object) -> Any: ...
    @overload
    def parse_query(self, model: type[_T]) -> _T:
        """Query string → model (string values are coerced to the field types)."""

    @overload
    def parse_query(self, model: object) -> Any: ...
    def text(self, encoding: str = "utf-8") -> str:
        """Body as a string. If it can't be decoded → BadRequest (400)."""

class Response:
    """HTTP response."""

    status: int
    body: bytes
    headers: dict[str, str | list[str]]
    """A list value produces multiple header lines."""
    keep_alive: bool

    # __new__, not __init__: the Cython class takes these in __cinit__
    def __new__(
        cls,
        body: bytes = b"",
        status: int = 200,
        headers: _HeadersArg | None = None,
        keep_alive: bool = True,
    ) -> Self: ...
    @classmethod
    def json(cls, data: object, status: int = 200, headers: _HeadersArg | None = None) -> Self:
        """
        Fast constructor for a JSON response.

            return Response.json({"id": 1})
            return Response.json({"error": "not found"}, status=404)
        """

    @classmethod
    def text(cls, data: str, status: int = 200, headers: _HeadersArg | None = None) -> Self: ...
    @classmethod
    def empty(cls, status: int = 204, headers: _HeadersArg | None = None) -> Self: ...
    def set_cookie(
        self,
        name: str,
        value: str = "",
        *,
        max_age: float | None = None,
        expires: datetime | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = False,
        httponly: bool = True,
        samesite: str | None = "lax",
    ) -> Self:
        """
        Add a Set-Cookie (can be called several times — the lines accumulate).

            resp.set_cookie("sid", token, max_age=3600, secure=True)

        Safe defaults: HttpOnly and SameSite=Lax. Enable Secure when serving
        over HTTPS. expires — datetime (naive is treated as UTC). samesite —
        "lax", "strict", "none" or None. Disallowed characters in the name, value
        or attributes → ValueError. Returns self.
        """

    def delete_cookie(
        self,
        name: str,
        *,
        path: str = "/",
        domain: str | None = None,
        secure: bool = False,
        httponly: bool = True,
        samesite: str | None = "lax",
    ) -> Self:
        """Delete a cookie on the client (path and domain must match those used to set it)."""

    def render(self, keep_alive: bool = True, head: bool = False) -> bytes:
        """
        Serialize to the HTTP/1.1 wire format.
        head=True (response to HEAD): headers as for GET, but no body.
        """
