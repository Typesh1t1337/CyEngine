import asyncio
import os
import re
import signal
from contextlib import asynccontextmanager

from cyengine import App, Limits, Response

PORT = 8771


@asynccontextmanager
async def running(grace=2, **limits):
    log = []

    async def fast(request):
        log.append("fast")
        return Response.text("fast-done")

    async def slow(request):
        log.append("slow-start")
        await asyncio.sleep(0.4)
        log.append("slow-end")
        return Response.text("slow-done")

    async def echo(request):
        return Response.text(f"{request.path}|{request.query_string.decode()}|{request.text()}")

    async def boom(request):
        raise RuntimeError("boom")

    app = App(limits=Limits(**limits))
    app.handle("GET", "/fast", fast)
    app.handle("GET", "/slow", slow)
    app.handle("GET", "/echo", echo)
    app.handle("POST", "/echo", echo)
    app.handle("GET", "/boom", boom)
    task = asyncio.create_task(app.serve(host="127.0.0.1", port=PORT, grace=grace))
    await asyncio.sleep(0.3)
    try:
        yield log
    finally:
        if not task.done():
            os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, 5)


def get(path: bytes, extra=b""):
    return b"GET " + path + b" HTTP/1.1\r\nHost: x\r\n" + extra + b"\r\n"


CLOSE = b"Connection: close\r\n"


async def send(*chunks: bytes, pause=0.05) -> bytes:
    """Send the chunks one by one and read until the server closes the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
    for chunk in chunks:
        writer.write(chunk)
        await writer.drain()
        await asyncio.sleep(pause)
    data = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return data


def responses(data: bytes):
    """[(status, body)] in the order received."""
    out = []
    while data:
        head, _, data = data.partition(b"\r\n\r\n")
        length = int(re.search(rb"Content-Length: (\d+)", head).group(1))
        out.append((int(head.split()[1]), data[:length].decode()))
        data = data[length:]
    return out


def check(*chunks, expected, **limits):
    async def main():
        async with running(**limits):
            assert responses(await send(*chunks)) == expected
    asyncio.run(main())


FAST = (200, "fast-done")
SLOW = (200, "slow-done")


def test_two_requests_in_one_packet_answered_in_order():
    check(get(b"/slow") + get(b"/fast", CLOSE), expected=[SLOW, FAST])


def test_second_request_split_across_packets():
    check(get(b"/fast") + b"GET /fa", b"st HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
          expected=[FAST, FAST])


def test_request_split_byte_by_byte():
    raw = (b"POST /echo?a=1&b=2 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n"
           b"Content-Length: 5\r\n\r\nhello")
    async def main():
        async with running():
            data = await send(*(raw[i:i + 1] for i in range(len(raw))), pause=0.002)
            assert responses(data) == [(200, "/echo|a=1&b=2|hello")]
    asyncio.run(main())


def test_pipelined_handlers_run_one_at_a_time():
    async def main():
        async with running() as log:
            await send(get(b"/slow") + get(b"/fast", CLOSE))
            assert log == ["slow-start", "slow-end", "fast"]
    asyncio.run(main())


def test_requests_arriving_while_handler_runs():
    check(get(b"/slow"), get(b"/fast"), get(b"/slow", CLOSE), expected=[SLOW, FAST, SLOW])


def test_long_pipeline():
    check(get(b"/fast") * 500 + get(b"/fast", CLOSE), expected=[FAST] * 501)


def test_bad_request_after_valid_one():
    check(get(b"/slow") + b"garbage\r\n\r\n", expected=[SLOW, (400, "Bad Request")])


def test_oversized_header_after_valid_one():
    check(get(b"/slow") + get(b"/fast", b"X-Big: " + b"a" * 1000 + b"\r\n"),
          expected=[SLOW, (431, "Request Header Fields Too Large")], max_header_size=512)


def test_oversized_body_after_valid_one():
    check(get(b"/slow") + b"POST /echo HTTP/1.1\r\nContent-Length: 101\r\n\r\n",
          expected=[SLOW, (413, "Payload Too Large")], max_body_size=100)


def test_unfinished_second_request_408_after_first_response():
    check(get(b"/slow") + b"GET /fa",
          expected=[SLOW, (408, "Request Timeout")], read_timeout=0.2)


def test_data_after_connection_close_ignored():
    check(get(b"/slow", CLOSE) + get(b"/fast"), expected=[SLOW])


def test_nothing_runs_after_closing_response():
    async def main():
        async with running() as log:
            data = await send(get(b"/boom") + get(b"/fast"))
            assert [s for s, _ in responses(data)] == [500]
            await asyncio.sleep(0.1)
            assert log == []
    asyncio.run(main())


def test_handler_timeout_drops_queued_requests():
    check(get(b"/slow") + get(b"/fast"),
          expected=[(503, "Service Unavailable")], handler_timeout=0.1)


def test_keepalive_timeout_after_pipeline():
    check(get(b"/slow") + get(b"/fast"), expected=[SLOW, FAST], keepalive_timeout=0.2)


def test_blank_line_between_requests_is_not_a_request():
    # an extra CRLF must not start the read timeout and cause a 408 while idle
    check(get(b"/fast"), b"\r\n", expected=[FAST], read_timeout=0.2, keepalive_timeout=0.6)


def test_upgrade_request_answered_as_http():
    check(get(b"/fast", b"Connection: upgrade\r\nUpgrade: h2c\r\n") + get(b"/fast"),
          expected=[FAST])


def test_shutdown_finishes_queued_requests():
    async def main():
        async with running() as log:
            client = asyncio.create_task(send(get(b"/slow") + get(b"/slow")))
            await asyncio.sleep(0.2)
            os.kill(os.getpid(), signal.SIGTERM)
            assert responses(await client) == [SLOW, SLOW]
    asyncio.run(main())


def test_deferred_reject_not_replaced_by_408():
    check(get(b"/slow") + get(b"/slow") + b"POST /echo HTTP/1.1\r\nContent-Length: 101\r\n\r\n",
          expected=[SLOW, SLOW, (413, "Payload Too Large")],
          max_body_size=100, read_timeout=0.1)
