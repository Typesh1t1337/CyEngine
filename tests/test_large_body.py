"""Large response bodies are written separately from the headers, without being copied."""
import asyncio
import re
import signal

import pytest

from cyengine import App, Response

PORT = 8772
LARGE = b"L" * (256 * 1024)
SMALL = b"s" * 100


class FakeTransport:
    def __init__(self, fail_on_first_write=False):
        self.writes = []
        self.closed = False
        self.fail_on_first_write = fail_on_first_write

    def write(self, data):
        self.writes.append(data)
        if self.fail_on_first_write:
            self.closed = True        # what a real transport does after a socket error

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed

    def pause_reading(self):
        pass

    def resume_reading(self):
        pass


def handled(response, method=b"GET", transport=None):
    """Run one request through the protocol and return the transport."""
    transport = transport or FakeTransport()

    async def handler(request):
        return response

    async def main():
        app = App()
        app.handle(["GET", "HEAD"], "/", handler)
        app._router = app._build_router()
        protocol = app._make_protocol(asyncio.get_running_loop())
        protocol.connection_made(transport)
        protocol.data_received(method + b" / HTTP/1.1\r\nHost: x\r\n\r\n")
        await asyncio.wait(set(app._tasks), timeout=3)

    asyncio.run(main())
    return transport


def without_date(raw: bytes) -> bytes:
    return re.sub(rb"Date: [^\r]+\r\n", b"", raw)


def test_large_body_is_written_as_is_after_headers():
    response = Response(LARGE, headers={"X-One": "1"})
    writes = handled(response).writes
    assert len(writes) == 2
    assert writes[1] is response.body                     # the same object: no copy
    assert without_date(b"".join(writes)) == without_date(response.render())


def test_small_body_is_written_in_one_piece():
    response = Response(SMALL)
    writes = handled(response).writes
    assert len(writes) == 1
    assert without_date(writes[0]) == without_date(response.render())


@pytest.mark.parametrize("size, count", [(32 * 1024 - 1, 1), (32 * 1024, 2)])
def test_split_threshold(size, count):
    writes = handled(Response(b"x" * size)).writes
    assert len(writes) == count
    assert b"".join(writes).endswith(b"\r\n\r\n" + b"x" * size)


def test_head_sends_headers_only():
    writes = handled(Response(LARGE), method=b"HEAD").writes
    assert len(writes) == 1
    assert b"Content-Length: %d\r\n" % len(LARGE) in writes[0]
    assert writes[0].endswith(b"\r\n\r\n")


def test_overridden_render_is_respected():
    class Custom(Response):
        def render(self, keep_alive=True, head=False):
            return b"custom"

    assert handled(Custom(LARGE)).writes == [b"custom"]


def test_none_body_without_content_still_works():
    response = Response(status=204)
    response.body = None
    writes = handled(response).writes
    assert len(writes) == 1
    assert writes[0].startswith(b"HTTP/1.1 204")


def test_invalid_header_with_large_body_gives_500():
    writes = handled(Response(LARGE, headers={"X-Bad": "a\r\nb"})).writes
    assert len(writes) == 1
    assert writes[0].startswith(b"HTTP/1.1 500")


def test_body_not_written_if_transport_failed_on_headers():
    transport = handled(Response(LARGE), transport=FakeTransport(fail_on_first_write=True))
    assert len(transport.writes) == 1


@pytest.mark.parametrize("loop_name", ["asyncio", "uvloop"])
def test_large_bodies_arrive_intact_and_in_order(loop_name):
    run = asyncio.run if loop_name == "asyncio" else pytest.importorskip("uvloop").run
    # bigger than the socket buffers, so writes are partial and get buffered
    bodies = {n: bytes([97 + n]) * (4 * 1024 * 1024 + n) for n in range(3)}

    async def handler(request):
        return Response(bodies[request.path_params["n"]])

    async def main():
        app = App()
        app.handle("GET", "/b/<int:n>", handler)
        server = asyncio.create_task(app.serve(host="127.0.0.1", port=PORT, grace=2))
        await asyncio.sleep(0.3)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
            for n in (0, 1, 2):
                extra = b"Connection: close\r\n" if n == 2 else b""
                writer.write(b"GET /b/%d HTTP/1.1\r\nHost: x\r\n%s\r\n" % (n, extra))
            await asyncio.sleep(0.3)             # let the server fill the buffers
            data = await asyncio.wait_for(reader.read(), 10)
            writer.close()
            for n in (0, 1, 2):
                head, _, data = data.partition(b"\r\n\r\n")
                assert head.startswith(b"HTTP/1.1 200")
                assert data[:len(bodies[n])] == bodies[n]
                data = data[len(bodies[n]):]
            assert data == b""
        finally:
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(server, 5)

    run(main())
