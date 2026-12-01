# cython: language_level=3
# cython: boundscheck=False
# cython: wraparound=False
# cython: nonecheck=False
"""
CyFrame Protocol — TCP → HTTP → handler → TCP.

Pipeline for each request:
  data_received → httptools (C parser) → Request → handler → Response.render() → transport.write()

Key decisions:
  - HttpProtocol uses __slots__ — no __dict__, fast attribute access
  - keep-alive out of the box — one parser per connection, request state
    is reset in on_message_begin
  - pipelining: requests on one connection run one at a time, responses are sent
    in request order; while the queue is not empty, socket reading is paused
  - transport.write() is synchronous — no await, data goes straight to the kernel buffer
  - large bodies are written separately from the headers, so they are not copied
    into the rendered response
  - all preallocated responses (404, 405, 500) are created once at import
"""

import asyncio
import logging
from collections import deque
import httptools

from cyengine.core._types import (
    Request, Response, date_header,
    RouterNotFound, MethodNotAllowed,
)

from cyengine.errors import HTTPError

log = logging.getLogger("cyengine")


# ─── Preallocated responses for common errors ────────────────────────────────
# Created once at module import, not on every request

# Connection-level rejections (before/outside the handler chain): (code, reason phrase).
# The body is assembled at send time — so the response carries a current Date.

cdef dict _HEADER_NAMES = {}
cdef dict _METHODS = {m: m.decode() for m in
                      (b"GET", b"HEAD", b"POST", b"PUT", b"DELETE", b"PATCH", b"OPTIONS")}

# from this size on, the body is passed to the transport as is, after the headers;
# below it, one write() with a small copy is no slower than two writes
# (on the stock asyncio loop two writes lose up to this size)
cdef Py_ssize_t _SPLIT_BODY = 32 * 1024

cdef int _DL_IDLE = 1
cdef int _DL_READ = 2

cdef tuple _E400 = (400, "Bad Request")
cdef tuple _E408 = (408, "Request Timeout")
cdef tuple _E413 = (413, "Payload Too Large")
cdef tuple _E431 = (431, "Request Header Fields Too Large")
cdef tuple _E500 = (500, "Internal Server Error")
cdef tuple _E503 = (503, "Service Unavailable")


def _raw(tuple err):
    code, reason = err
    body = reason.encode()
    return (
        f"HTTP/1.1 {code} {reason}\r\nServer: cyframe\r\n".encode()
        + date_header()
        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )


# ─── Protocol ────────────────────────────────────────────────────────────────

class HttpProtocol(asyncio.Protocol):
    """
    asyncio.Protocol — one instance per TCP connection.

    Why not a cdef class:
      asyncio requires subclassing Protocol — a Python class.
      We compensate with __slots__ and a minimum of Python objects on the hot path.

    Lifecycle:
      connection_made → [data_received]* → connection_lost
      on_message_begin → ... → on_message_complete = one HTTP request;
      one packet may hold several requests or only part of one
    """

    __slots__ = (
        "_transport",   # asyncio.Transport — bytes are written here
        "_parser",      # httptools.HttpRequestParser
        "_request",     # Request currently being received
        "_url",         # URL of the current request (the parser delivers it in chunks)
        "_queue",       # received requests waiting their turn (None until there are any)
        "_last",        # True — no new requests are accepted from this connection
        "_router",      # Router from App
        "_app",         # App — for access to pools and providers
        "_loop",        # event loop — for create_task / call_later
        "_deadline",    # loop.time() when the read/keep-alive timeout fires (0 — none)
        "_deadline_kind",  # _DL_IDLE / _DL_READ
        "_inflight",    # requests being processed on this connection (0 or 1)
        "_receiving",   # True until the current request is fully received
        "_reject",      # pending rejection response (413/431/...) → close the connection
        "_headers_done",
        "_hdr_bytes",   # size of URL + headers (as reported by parser callbacks)
        "_recv_bytes",  # bytes received before the end of headers
        "_completed",   # True if at least one request ended within the current packet
        "_max_header", "_max_body",
        "_read_timeout", "_keepalive_timeout", "_handler_timeout",
    )

    def __init__(self, router, app, loop):
        self._router    = router
        self._app       = app
        self._loop      = loop
        self._transport = None
        self._parser    = None
        self._request   = None
        self._url       = b""
        self._queue     = None
        self._last      = False
        self._deadline  = 0.0
        self._deadline_kind = _DL_IDLE
        self._inflight  = 0
        self._receiving = False
        self._reject    = None
        self._headers_done = False
        self._hdr_bytes  = 0
        self._recv_bytes = 0
        self._completed  = False
        lim = app._limits
        self._max_header        = lim.max_header_size
        self._max_body          = lim.max_body_size
        self._read_timeout      = lim.read_timeout
        self._keepalive_timeout = lim.keepalive_timeout
        self._handler_timeout   = lim.handler_timeout

    # ── asyncio callbacks ────────────────────────────────────────────────────

    def connection_made(self, transport):
        self._transport = transport
        self._app._protocols.add(self)
        self._parser = httptools.HttpRequestParser(self)
        self._arm_idle()

    def connection_lost(self, exc):
        self._transport = None
        self._queue = None
        self._app._protocols.discard(self)

    def close(self):
        if self._transport is not None:
            self._transport.close()

    def shutdown(self):
        """Server shutdown: finish accepted requests and close the connection."""
        self._last = True
        if self._inflight == 0:
            self.close()

    def data_received(self, data):
        # no `bytes` annotation: Cython enforces it, and the Windows event loop of
        # Python 3.11 passes a bytearray; the parser copies what it keeps
        if self._reject is not None or self._last:
            return

        self._completed = False
        try:
            self._parser.feed_data(data)
        except httptools.HttpParserUpgrade:
            pass           # the request was already handled in on_message_complete
        except httptools.HttpParserError:
            # after the last request (Connection: close) trailing data is simply ignored
            if not self._last:
                self._fail(self._reject or _E400)
            return

        if (self._reject is None and self._receiving and not self._headers_done
                and not self._completed and self._max_header is not None):
            # headers are not finished yet — the parser buffers bytes without callbacks
            self._recv_bytes += len(data)
            if self._recv_bytes > self._max_header:
                self._reject = _E431

        if self._reject is not None:
            self._fail(self._reject)
        elif self._queue:
            self._deadline = 0.0       # reading is paused — the delay is not the client's fault

    # ── httptools callbacks (called synchronously from feed_data) ────────────

    def on_message_begin(self):
        self._request = Request()
        self._url = b""
        self._headers_done = False
        self._hdr_bytes    = 0
        self._recv_bytes   = 0
        # first byte of a new request: idle time is over, the read timeout starts
        self._receiving = True
        self._arm(self._read_timeout, _DL_READ)

    def on_url(self, url: bytes):
        if self._reject is not None:
            return
        self._hdr_bytes += len(url)
        if self._max_header is not None and self._hdr_bytes > self._max_header:
            self._reject = _E431
            return
        # a URL split across packets arrives in several calls
        self._url = url if not self._url else self._url + url

    def on_header(self, name: bytes, value: bytes):
        if self._reject is not None:
            return
        self._hdr_bytes += len(name) + len(value) + 4
        if self._max_header is not None and self._hdr_bytes > self._max_header:
            self._reject = _E431
            return
        # header names repeat from request to request — cache instead of decode+lower
        key = _HEADER_NAMES.get(name)
        if key is None:
            key = name.decode("latin-1").lower()
            if len(_HEADER_NAMES) < 512:      # capped: a client cannot bloat memory
                _HEADER_NAMES[name] = key
        self._request.headers[key] = value.decode("latin-1")

    def on_headers_complete(self):
        if self._reject is not None:
            return
        self._headers_done = True
        cdef object req = self._request
        cdef bytes url = self._url
        if b"?" in url:
            decoded = url.decode("ascii", errors="replace")
            idx = decoded.index("?")
            req.path         = decoded[:idx]
            req.query_string = url[idx + 1:]   # bytes — parsed lazily
        else:
            req.path = url.decode("ascii", errors="replace")

        raw = self._parser.get_method()
        method = _METHODS.get(raw)
        req.method = method if method is not None else raw.decode("ascii")

        if self._max_body is not None:
            cl = req.headers.get("content-length")
            if cl is not None:
                try:
                    too_big = int(cl) > self._max_body
                except ValueError:
                    too_big = False
                if too_big:
                    self._reject = _E413

    def on_body(self, body: bytes):
        if self._reject is not None:
            return
        if (self._max_body is not None
                and len(self._request._body) + len(body) > self._max_body):
            self._reject = _E413
            return
        req = self._request
        cur = req._body
        if not cur:
            req._body = body                 # single chunk — no copy
        elif type(cur) is bytes:
            buf = bytearray(cur)
            buf += body
            req._body = buf
        else:
            cur += body

    def on_message_complete(self):
        if self._reject is not None or self._last:
            return
        cdef bint keep_alive = self._parser.should_keep_alive()
        if self._parser.should_upgrade():
            # Upgrade/CONNECT are not supported: respond as to a regular request and
            # close. The parser does not read the body of such a request — that is a
            # rejection, not a handler call with an empty body.
            headers = self._request.headers
            if ("transfer-encoding" in headers
                    or headers.get("content-length", "0") != "0"):
                self._reject = _E400
                return
            keep_alive = False
        self._receiving = False
        self._completed = True
        self._deadline = 0.0
        if not keep_alive:
            self._last = True
        if self._inflight == 0:
            self._start(self._request, keep_alive)
            return
        # the previous request is still being processed — join the queue
        if self._queue is None:
            self._queue = deque()
        if not self._queue and self._transport is not None:
            self._transport.pause_reading()
        self._queue.append((self._request, keep_alive))

    # ── request processing ───────────────────────────────────────────────────

    async def _handle(self, request, bint keep_alive):
        """
        Hot path of every request.
        Routing → handler → serialization → write.
        """
        cdef object  handler, response
        cdef dict    params
        cdef bytes   body = None       # set when the body is written separately
        cdef bint    head

        try:
            # routing; 404/405 are regular handlers (they raise HTTPError), so they
            # go through middleware and error handlers, and keep-alive is preserved
            try:
                handler, params = self._router.match(request.method, request.path)
            except RouterNotFound:
                handler, params = self._app._h404, {}
            except MethodNotAllowed:
                handler, params = self._app._h405, {}

            # pass the context into the request
            request.path_params = params
            request._app        = self._app
            request._transport  = self._transport

            # handler — the handler's bound `handle`, already wrapped in middleware
            try:
                response = await handler(request)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task not in self._app._timed_out:
                    raise                      # cancelled because the server is stopping
                self._app._timed_out.discard(task)
                task.uncancel()
                log.warning("handler timeout (%ss) in %s %s",
                            self._handler_timeout, request.method, request.path)
                self._write(_raw(_E503), keep_alive=False)
                return
            except HTTPError as exc:
                # expected error from the handler — a normal response, connection stays open
                response = exc.response(request)
            except Exception:
                log.exception("unhandled error in %s %s", request.method, request.path)
                self._write(_raw(_E500), keep_alive=False)
                return

            if not isinstance(response, Response):
                log.error("handler for %s %s returned %s, expected Response",
                          request.method, request.path, type(response).__name__)
                self._write(_raw(_E500), keep_alive=False)
                return

            try:
                head = request.method == "HEAD"
                # exact type only: a subclass may override render()
                if (not head and type(response) is Response
                        and response.body is not None
                        and len(response.body) >= _SPLIT_BODY):
                    body = response.body
                    head = True            # render the headers only
                raw = response.render(keep_alive, head)
            except Exception:
                # invalid header (CR/LF, not latin-1, bad name): don't leave the client without a response
                log.exception("invalid response for %s %s", request.method, request.path)
                self._write(_raw(_E500), keep_alive=False)
                return
            self._write(raw, keep_alive, body)
        except asyncio.CancelledError:
            self.close()           # server shutdown: queued requests are not executed
            raise
        finally:
            self._finish()

    # ── request queue ────────────────────────────────────────────────────────

    def _start(self, request, bint keep_alive):
        self._inflight += 1
        task = self._loop.create_task(self._handle(request, keep_alive))
        # the handler deadline is stored in a dict; the sweeper (server.py) cancels it
        self._app._tasks[task] = (
            self._loop.time() + self._handler_timeout
            if self._handler_timeout is not None else 0.0
        )
        task.add_done_callback(self._task_done)

    def _finish(self):
        """The response to the current request is sent — decide what comes next."""
        self._inflight -= 1
        transport = self._transport
        if transport is None or transport.is_closing():
            self._queue = None     # after Connection: close nothing else is executed
            return
        if self._queue:
            request, keep_alive = self._queue.popleft()
            self._start(request, keep_alive)
            if not self._queue:
                transport.resume_reading()
                if self._receiving and self._reject is None:
                    self._arm(self._read_timeout, _DL_READ)
        elif self._reject is not None:
            self._write(_raw(self._reject), keep_alive=False)   # deferred rejection
        elif self._last:
            transport.close()
        elif not self._receiving:
            self._arm_idle()

    # ── helpers ──────────────────────────────────────────────────────────────

    def _write(self, bytes data, bint keep_alive, bytes body=None):
        transport = self._transport
        if transport is None:
            return
        transport.write(data)
        # a failed write closes the transport — nothing more goes into it
        if body is not None and not transport.is_closing():
            transport.write(body)
        if not keep_alive:
            transport.close()

    # ── timers and rejections ────────────────────────────────────────────────

    def _task_done(self, task):
        self._app._tasks.pop(task, None)
        self._app._timed_out.discard(task)    # the cancellation may not have been delivered
        if task.cancelled():
            self.close()    # cancelled before start — no response, _finish was never called

    def _arm(self, delay, int kind):
        """A deadline is just a number; no per-request timers, the sweeper checks it."""
        if delay is None:
            self._deadline = 0.0
        else:
            self._deadline = self._loop.time() + delay
            self._deadline_kind = kind

    def _arm_idle(self):
        self._arm(self._keepalive_timeout, _DL_IDLE)

    def _check_deadline(self, double now):
        """Called by the sweeper once per interval."""
        if self._deadline == 0.0 or now < self._deadline:
            return
        self._deadline = 0.0
        if self._deadline_kind == _DL_READ:
            self._fail(_E408)                      # request not fully read (slowloris)
        elif self._inflight == 0 and not self._receiving:
            self.close()                           # idle keep-alive connection

    def _fail(self, tuple err):
        """
        Send a rejection and close the connection; further data is ignored.
        If earlier requests are still unanswered, it is sent after them (_finish).
        """
        self._deadline = 0.0
        self._reject = err
        if self._inflight == 0:
            self._write(_raw(err), keep_alive=False)
