"""The event loop may deliver socket data as any bytes-like object, not only bytes."""
import asyncio

import pytest

from cyengine import App, Response


class FakeTransport:
    def __init__(self):
        self.written = bytearray()
        self.closed = False

    def write(self, data):
        self.written += data

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed


async def echo(request):
    return Response.text(f"{request.headers['x-name']} {request.body().decode()}")


@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview])
def test_data_received_accepts_bytes_like(kind):
    async def main():
        app = App()
        app.handle("POST", "/echo", echo)
        app._router = app._build_router()
        protocol = app._make_protocol(asyncio.get_running_loop())
        transport = FakeTransport()
        protocol.connection_made(transport)

        raw = (b"POST /echo HTTP/1.1\r\nHost: x\r\nX-Name: abc\r\n"
               b"Content-Length: 10\r\nConnection: close\r\n\r\n0123456789")
        # split inside the URL, a header and the body
        for start, end in ((0, 8), (8, 30), (30, len(raw) - 4), (len(raw) - 4, len(raw))):
            chunk = bytearray(raw[start:end])
            protocol.data_received(kind(chunk))
            if kind is not bytes:
                chunk[:] = b"?" * len(chunk)  # the loop may reuse its buffer

        await asyncio.wait(set(app._tasks), timeout=3)
        assert transport.written.startswith(b"HTTP/1.1 200")
        assert transport.written.endswith(b"abc 0123456789")

    asyncio.run(main())
