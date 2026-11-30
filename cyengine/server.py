import asyncio
from collections.abc import Callable
import os
import signal
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cyengine.app import App

uvloop: ModuleType | None = None
try:
    import uvloop as _uvloop
    uvloop = _uvloop
    _UVLOOP = True
except ImportError:
    _UVLOOP = False


async def serve(app: "App", host: str, port: int, backlog: int = 2048,
                grace: float = 10.0) -> None:
    """
    Start the server and block until SIGINT/SIGTERM.

    After the signal: stops accepting connections, waits for in-flight requests
    (up to `grace` seconds), closes keep-alive connections and returns control —
    the dependency cleanup code in main() runs next.
    """
    loop = asyncio.get_running_loop()
    app._router = app._build_router()

    server = await loop.create_server(
        lambda: app._make_protocol(loop),
        host=host,
        port=port,
        # Windows has no SO_REUSEPORT, and asyncio raises if it is requested
        reuse_port=os.name != "nt",
        backlog=backlog,
    )

    addr = server.sockets[0].getsockname()
    print(f"  cyengine  http://{addr[0]}:{addr[1]}")
    # the actual loop, not "is uvloop installed": serve() runs in whatever loop called it
    loop_name = type(loop).__module__.split(".")[0]
    hint = "" if loop_name == "uvloop" else "  (uvloop is faster: uvloop.run(main()))"
    print(f"  loop      {loop_name}{hint}")
    print(f"  pid       {os.getpid()}")

    sweeper = asyncio.create_task(_sweep(app, loop))

    stop = asyncio.Event()
    remove_signal_handlers = _on_stop_signal(loop, stop.set)

    try:
        await stop.wait()
    finally:
        remove_signal_handlers()
        sweeper.cancel()
        await _shutdown(app, server, grace)


async def _sweep(app: "App", loop: asyncio.AbstractEventLoop) -> None:
    """
    A single watchdog timer for the whole server instead of per-request timers:
    once per `interval` it checks read/keep-alive deadlines of connections and
    handler_timeout of requests. The hot path only has to store a number.
    """
    lim = app._limits
    active = [t for t in (lim.read_timeout, lim.keepalive_timeout, lim.handler_timeout)
              if t is not None]
    if not active:
        return
    interval = min(1.0, max(0.05, min(active) / 4))

    while True:
        await asyncio.sleep(interval)
        now = loop.time()
        for task, deadline in tuple(app._tasks.items()):
            if deadline and now >= deadline and task not in app._timed_out:
                app._timed_out.add(task)
                task.cancel()
        for proto in tuple(app._protocols):
            proto._check_deadline(now)


async def _shutdown(app: "App", server: asyncio.Server, grace: float) -> None:
    server.close()
    for proto in list(app._protocols):
        proto.shutdown()

    # loop: on a pipelining connection, the next task starts after the previous one
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace
    while app._tasks and (left := deadline - loop.time()) > 0:
        await asyncio.wait(set(app._tasks), timeout=left)

    pending = set(app._tasks)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    for proto in list(app._protocols):
        proto.close()

    try:
        await asyncio.wait_for(server.wait_closed(), timeout=5)
    except asyncio.TimeoutError:
        pass


def run(app: "App", host: str = "0.0.0.0", port: int = 8000) -> None:
    """Sync wrapper for applications without dependencies that need closing."""
    coro = serve(app, host, port)
    if _UVLOOP:
        # _UVLOOP is True only when the import above succeeded
        uvloop.run(coro)  # type: ignore[union-attr]
    else:
        asyncio.run(coro)


def _on_stop_signal(loop: asyncio.AbstractEventLoop,
                    callback: Callable[[], object]) -> Callable[[], None]:
    """
    Call `callback` in the loop on SIGINT/SIGTERM. Returns a function that
    removes the handlers.
    """
    signals = (signal.SIGINT, signal.SIGTERM)
    try:
        for sig in signals:
            loop.add_signal_handler(sig, callback)
    except NotImplementedError:
        # Windows event loops: use the signal module and hop back into the loop
        previous = {
            sig: signal.signal(sig, lambda *_: loop.call_soon_threadsafe(callback))
            for sig in signals
        }

        def remove() -> None:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    else:
        def remove() -> None:
            for sig in signals:
                loop.remove_signal_handler(sig)
    return remove
