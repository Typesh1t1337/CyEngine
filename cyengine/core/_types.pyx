# cython: language_level=3
# cython: boundscheck=False
# cython: wraparound=False
# cython: nonecheck=False

import re
import time
from datetime import datetime, timezone
from email.utils import format_datetime, formatdate
from http import HTTPStatus
from urllib.parse import unquote_plus

import orjson

from libc.string cimport memchr



class CyEngineError(Exception):
    """Base class for all framework errors."""


class RouterNotFound(CyEngineError):
    def __init__(self, method: str, path: str) -> None:
        super().__init__(f"{method} {path}")
        self.method  = method
        self.path    = path


class MethodNotAllowed(CyEngineError):
    def __init__(self, method: str, path: str) -> None:
        super().__init__(f"{method} {path}")
        self.method  = method
        self.path    = path


cdef str _decode_qs(bytes part):
    """%xx and '+' → characters; fast path for parts without escaping."""
    cdef str s = part.decode("utf-8", errors="replace")
    if b"%" in part or b"+" in part:
        return unquote_plus(s)
    return s


cdef dict _parse_cookies(str header):
    """Cookie: a=1; b="x y" → {"a": "1", "b": "x y"}; the first duplicate wins."""
    cdef dict result = {}
    cdef str part, k, eq, v
    for part in header.split(";"):
        k, eq, v = part.partition("=")
        k = k.strip()
        if not k or not eq:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == '"' and v[len(v) - 1] == '"':
            v = v[1:len(v) - 1]
        result.setdefault(k, v)
    return result


cdef dict _parse_query(bytes qs):
    """
    Query string parsing at C level.
    b"foo=1&bar=2" → {"foo": "1", "bar": "2"}
    Called lazily — only if the user accesses request.query.
    """
    if not qs:
        return {}

    cdef dict   result = {}
    cdef list   pairs  = qs.split(b"&")
    cdef bytes  pair, k, v
    cdef int    sep

    for pair in pairs:
        if not pair:
            continue
        k, _, v = pair.partition(b"=")
        result[_decode_qs(k)] = _decode_qs(v)

    return result


cdef dict _ADAPTERS = {}


cdef object _adapter(object model):
    """TypeAdapter per model — created once, then served from the cache."""
    ta = _ADAPTERS.get(model)
    if ta is None:
        try:
            from pydantic import TypeAdapter
        except ImportError:
            raise ImportError("request.parse() needs pydantic: pip install pydantic") from None
        ta = TypeAdapter(model)
        _ADAPTERS[model] = ta
    return ta


cdef object _jsonable(object value):
    try:
        orjson.dumps(value)
        return value
    except TypeError:
        return repr(value)


cdef object _invalid(object exc, str source):
    """pydantic.ValidationError → RequestValidationError (422). Cold path."""
    from cyengine.errors import RequestValidationError
    return RequestValidationError([
        {"type": e["type"], "loc": [source] + list(e["loc"]), "msg": e["msg"],
         "input": _jsonable(e.get("input"))}
        for e in exc.errors(include_url=False, include_context=False)
    ])


cdef bytes _dumps(object data):
    """
    Object → JSON bytes. dict/list — orjson; pydantic models (and containers
    holding models) — pydantic-core writes straight to bytes, no intermediate dict.
    """
    cdef object ser
    if type(data) is dict or type(data) is list:
        try:
            return orjson.dumps(data)
        except TypeError:
            from pydantic_core import to_json     # there is a model inside
            return to_json(data, by_alias=True)
    ser = getattr(type(data), "__pydantic_serializer__", None)
    if ser is not None:
        return ser.to_json(data, by_alias=True)
    try:
        return orjson.dumps(data)
    except TypeError:
        from pydantic_core import to_json
        return to_json(data, by_alias=True)


# ─── Request ─────────────────────────────────────────────────────────────────

cdef class Request:
    """
    HTTP Request — cdef class.

    Fields are declared with cdef → stored in a C struct, not in __dict__.
    Access is faster than to attributes of a regular Python object.

    headers are stored as dict[str, str] — decoding happens once, during
    parsing in HttpProtocol, not on every .header() call.

    _query = None until .query is first accessed (lazy parsing).
    """

    # public — directly available to the user
    cdef public str    method
    cdef public str    path
    cdef public bytes  query_string
    cdef public dict   headers        # str → str, decoded once
    cdef public dict   path_params    # str → Any, typed by router

    # private — protocol infrastructure
    cdef public object    _body       # bytes (single chunk, no copy) | bytearray
    cdef        dict      _query      # None until the first .query
    cdef        dict      _state      # None until the first .state
    cdef        dict      _cookies    # None until the first .cookies
    cdef public object    _app
    cdef public object    _transport

    def __cinit__(self):
        self.method       = ""
        self.path         = ""
        self.query_string = b""
        self.headers      = {}
        self.path_params  = {}
        self._body        = b""
        self._query       = None
        self._state       = None
        self._cookies     = None
        self._app         = None
        self._transport   = None

    # ── headers ──────────────────────────────────────────────────────────────

    cpdef str header(self, str name, str default=""):
        """
        Get a header by name (case-insensitive).
        Names are stored in lowercase — lowercased once during parsing.
        """
        return self.headers.get(name.lower(), default)

    # ── query string ─────────────────────────────────────────────────────────

    @property
    def query(self) -> dict:
        """
        Lazy query string parsing.
        /users?page=2&limit=10 → {"page": "2", "limit": "10"}
        Parsed only on first access.
        """
        if self._query is None:
            self._query = _parse_query(self.query_string)
        return self._query

    @property
    def cookies(self) -> dict:
        """Request cookies: {"name": "value"}. Parsed on first access."""
        if self._cookies is None:
            self._cookies = _parse_cookies(self.headers.get("cookie", ""))
        return self._cookies

    # ── client ───────────────────────────────────────────────────────────────

    @property
    def client(self):
        """Client address: (host, port), or None if the connection is already closed."""
        if self._transport is None:
            return None
        return self._transport.get_extra_info("peername")

    # ── state ────────────────────────────────────────────────────────────────

    @property
    def state(self) -> dict:
        """
        Arbitrary per-request data — for passing from middleware to the handler.

            request.state["user"] = user        # in middleware
            user = request.state["user"]        # in the handler
        """
        if self._state is None:
            self._state = {}
        return self._state

    # ── body ─────────────────────────────────────────────────────────────────

    cpdef bytes body(self):
        """Raw request body."""
        return bytes(self._body)

    cpdef object json(self):
        """
        Deserialize the body as JSON with orjson.
        Invalid or empty JSON → BadRequest (400).
        """
        try:
            return orjson.loads(self._body)
        except orjson.JSONDecodeError:
            from cyengine.errors import BadRequest
            raise BadRequest("invalid JSON body") from None

    cpdef object parse(self, object model):
        """
        Body (JSON) → instance of a pydantic model (or of any type TypeAdapter
        understands: list[Model], dict[str, int]). Parses and validates in a single
        pass in Rust (validate_json): no intermediate dict/list, the body isn't copied.
        On failure → RequestValidationError (422).

            user = request.parse(CreateUser)
        """
        ta = _adapter(model)
        try:
            return ta.validate_json(self._body)
        except Exception as exc:
            from pydantic import ValidationError
            if isinstance(exc, ValidationError):
                raise _invalid(exc, "body") from None
            raise

    cpdef object parse_query(self, object model):
        """Query string → model (string values are coerced to the field types)."""
        ta = _adapter(model)
        try:
            return ta.validate_python(self.query)
        except Exception as exc:
            from pydantic import ValidationError
            if isinstance(exc, ValidationError):
                raise _invalid(exc, "query") from None
            raise

    cpdef str text(self, str encoding="utf-8"):
        """Body as a string. If it can't be decoded → BadRequest (400)."""
        try:
            return self._body.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            from cyengine.errors import BadRequest
            raise BadRequest(f"body is not valid {encoding}") from None

    # ── repr ─────────────────────────────────────────────────────────────────

    def __repr__(self):
        return f"<Request {self.method} {self.path}>"


# ─── Response ────────────────────────────────────────────────────────────────

# Preallocated status lines — no allocation per request
cdef dict _STATUS_LINES = {
    200: b"HTTP/1.1 200 OK\r\n",
    201: b"HTTP/1.1 201 Created\r\n",
    204: b"HTTP/1.1 204 No Content\r\n",
    400: b"HTTP/1.1 400 Bad Request\r\n",
    401: b"HTTP/1.1 401 Unauthorized\r\n",
    403: b"HTTP/1.1 403 Forbidden\r\n",
    404: b"HTTP/1.1 404 Not Found\r\n",
    405: b"HTTP/1.1 405 Method Not Allowed\r\n",
    409: b"HTTP/1.1 409 Conflict\r\n",
    422: b"HTTP/1.1 422 Unprocessable Entity\r\n",
    429: b"HTTP/1.1 429 Too Many Requests\r\n",
    500: b"HTTP/1.1 500 Internal Server Error\r\n",
    502: b"HTTP/1.1 502 Bad Gateway\r\n",
    503: b"HTTP/1.1 503 Service Unavailable\r\n",
}

cdef long _date_sec = 0
cdef bytes _date_line = b""


cpdef bytes date_header():
    """`Date: ...\\r\\n` line; formatted once per second, not for every response."""
    global _date_sec, _date_line
    cdef long now = <long>time.time()
    if now != _date_sec:
        _date_sec = now
        _date_line = b"Date: " + formatdate(now, usegmt=True).encode() + b"\r\n"
    return _date_line


def _reason(int status):
    try:
        return HTTPStatus(status).phrase.encode()
    except ValueError:
        return b"Unknown"


cdef dict _HEADER_KEYS = {}

# RFC 9110 token: header / cookie name. Space, ':', CR, LF, etc. are not allowed.
_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


# cookie-octet per RFC 6265: no CTL, space, ", comma, ;, \\ or non-ASCII
_COOKIE_VALUE_BAD = re.compile(r'[\x00-\x20",;\\\x7f-\uffff]')
_ATTR_BAD = re.compile(r"[\x00-\x1f;\x7f]")


def _check_attr(str what, str value):
    if _ATTR_BAD.search(value) is not None:
        raise ValueError(f"invalid cookie {what}: ';' and control characters are not allowed")


cdef bytes _header_key(str name):
    """Validates a header name and caches the ready-made `Name: ` string."""
    if _TOKEN.fullmatch(name) is None:
        raise ValueError(f"invalid header name {name!r}")
    cdef bytes kline = name.encode("latin-1") + b": "
    if len(_HEADER_KEYS) < 256:
        _HEADER_KEYS[name] = kline
    return kline


cdef dict _VALUES = {}      # already validated values → bytes (application/json etc. repeat)


cdef bytes _header_value(str name, str value):
    """CR / LF / NUL in a value = header injection (forged headers and response body)."""
    cdef bytes vb = _VALUES.get(value)
    if vb is not None:
        return vb
    vb = value.encode("latin-1")
    if b"\r" in vb or b"\n" in vb or b"\0" in vb:
        raise ValueError(f"invalid value for header {name!r}: CR, LF and NUL are not allowed")
    if len(_VALUES) < 256 and len(vb) <= 128:     # capped: unique values won't bloat memory
        _VALUES[value] = vb
    return vb


cdef bytes _SERVER   = b"Server: cyframe\r\n"
cdef bytes _CONN_KA  = b"Connection: keep-alive\r\n"
cdef bytes _CONN_CL  = b"Connection: close\r\n"
cdef bytes _CRLF     = b"\r\n"


cdef class Response:
    """
    HTTP Response — cdef class.

    headers are stored as dict[str, str] — encoded in render(),
    which is called once per request.
    """
    cdef public int    status
    cdef public bytes  body
    cdef public dict   headers    # str → str | list[str] (multiple lines)
    cdef public bint   keep_alive

    def __cinit__(self,
                  bytes body      = b"",
                  int   status    = 200,
                  dict  headers   = None,
                  bint  keep_alive = True):
        self.status     = status
        self.body       = body
        self.headers    = headers if headers is not None else {}
        self.keep_alive = keep_alive

    @classmethod
    def json(cls, object data, int status = 200, dict headers = None):
        """
        Fast constructor for a JSON response.

        Usage:
            return Response.json({"id": 1})
            return Response.json({"error": "not found"}, status=404)
        """
        cdef dict h = headers if headers is not None else {}
        h.setdefault("Content-Type", "application/json")
        return cls(body=_dumps(data), status=status, headers=h)

    @classmethod
    def text(cls, str data, int status = 200, dict headers = None):
        cdef dict h = headers if headers is not None else {}
        h.setdefault("Content-Type", "text/plain; charset=utf-8")
        return cls(body=data.encode("utf-8"), status=status, headers=h)

    @classmethod
    def empty(cls, int status = 204, dict headers = None):
        return cls(body=b"", status=status, headers=headers)

    def set_cookie(self, str name, str value = "", *, object max_age = None,
                   object expires = None, str path = "/", object domain = None,
                   bint secure = False, bint httponly = True, object samesite = "lax"):
        """
        Add a Set-Cookie (can be called several times — the lines accumulate).

            resp.set_cookie("sid", token, max_age=3600, secure=True)

        Safe defaults: HttpOnly and SameSite=Lax. Enable Secure when serving
        over HTTPS. expires — datetime (naive is treated as UTC). Disallowed characters
        in the name, value or attributes → ValueError (encode a value containing ';',
        space, quote, comma, '\\' or non-ASCII with urllib.parse.quote).
        Returns self.
        """
        if _TOKEN.fullmatch(name) is None:
            raise ValueError(f"invalid cookie name {name!r}")
        if _COOKIE_VALUE_BAD.search(value) is not None:
            raise ValueError("invalid cookie value: ';', ',', '\\', quotes, whitespace, "
                             "control and non-ASCII characters are not allowed (urllib.parse.quote it)")
        cdef list parts = [name + "=" + value]
        if max_age is not None:
            parts.append("Max-Age=" + str(int(max_age)))
        if expires is not None:
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            parts.append("Expires=" + format_datetime(expires.astimezone(timezone.utc), usegmt=True))
        if path:
            _check_attr("path", path)
            parts.append("Path=" + path)
        if domain:
            _check_attr("domain", domain)
            parts.append("Domain=" + domain)
        if secure:
            parts.append("Secure")
        if httponly:
            parts.append("HttpOnly")
        if samesite is not None:
            ss = str(samesite).lower()
            if ss not in ("lax", "strict", "none"):
                raise ValueError(f"samesite must be 'lax', 'strict', 'none' or None, got {samesite!r}")
            if ss == "none" and not secure:
                raise ValueError("SameSite=None requires secure=True (browsers reject it otherwise)")
            parts.append("SameSite=" + ss.capitalize())

        cookie = "; ".join(parts)
        cur = self.headers.get("Set-Cookie")
        if cur is None:
            self.headers["Set-Cookie"] = [cookie]
        elif type(cur) is str:
            self.headers["Set-Cookie"] = [cur, cookie]
        else:
            cur.append(cookie)
        return self

    def delete_cookie(self, str name, *, str path = "/", object domain = None,
                      bint secure = False, bint httponly = True, object samesite = "lax"):
        """Delete a cookie on the client (path and domain must match those used to set it)."""
        return self.set_cookie(name, "", max_age=0, expires=datetime(1970, 1, 1, tzinfo=timezone.utc),
                               path=path, domain=domain, secure=secure, httponly=httponly,
                               samesite=samesite)

    cpdef bytes render(self, bint keep_alive = True, bint head = False):
        """
        Serialize to the HTTP/1.1 wire format.
        Called once per request by the protocol.

        head=True (response to HEAD): headers as for GET, including
        Content-Length, but no body.
        """
        cdef bytearray buf
        cdef bytes     status_line
        cdef bytes     cl_header

        # status line — from the prealloc dict, O(1) lookup
        status_line = _STATUS_LINES.get(self.status)
        if status_line is None:      # rare code: build the line (it used to be built every time)
            status_line = (b"HTTP/1.1 " + str(self.status).encode() + b" "
                           + _reason(self.status) + _CRLF)

        # 1xx / 204 / 304 have no body and must not send Content-Length
        if self.status < 200 or self.status == 204 or self.status == 304:
            cl_header = b""
        else:
            cl_header = b"Content-Length: " + str(len(self.body)).encode() + _CRLF

        buf  = bytearray(status_line)
        buf += _SERVER
        buf += date_header()
        buf += _CONN_KA if keep_alive else _CONN_CL
        buf += cl_header

        # user headers; the value is a str or a list of str (multiple lines,
        # needed for Set-Cookie)
        cdef str k
        cdef object v, item
        cdef bytes kline
        for k, v in self.headers.items():
            kline = _HEADER_KEYS.get(k)      # "Content-Type" → b"Content-Type: " once
            if kline is None:
                kline = _header_key(k)
            if type(v) is str:
                buf += kline
                buf += _header_value(k, v)
                buf += _CRLF
            else:
                for item in v:
                    buf += kline
                    buf += _header_value(k, item)
                    buf += _CRLF

        buf += _CRLF

        if self.body and not head:
            buf += self.body

        return bytes(buf)

    def __repr__(self):
        return f"<Response {self.status} {len(self.body)}b>"
