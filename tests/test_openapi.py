import asyncio
import json
import signal
import warnings
from contextlib import asynccontextmanager

import pytest
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from cyengine import App, OpenAPI, Response

PORT = 8775


class CamelMixin(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class Address(CamelMixin):
    zip_code: str


class UserIn(CamelMixin):
    first_name: str
    home_address: Address | None = None


class UserOut(UserIn):
    user_id: int


class Page(CamelMixin):
    page_size: int = 10
    sort_by: str | None = None


class Err(BaseModel):
    detail: str


async def ok(request):
    return Response.json({})


def make(**kw):
    app = App(openapi=OpenAPI(title="T", version="2", **kw))
    api = app.group("/api")

    api.handle("POST", "/users", ok, request=UserIn, response=UserOut, status=201,
               responses={404: Err, 401: "Unauthorized"}, tags=["users"], summary="Create")
    api.handle("GET", "/users/<int:id>", ok, response=list[UserOut], query=Page)
    app.get("/plain")(ok)
    return app


def test_camel_case_aliases_in_both_directions():
    spec = make().openapi()
    schemas = spec["components"]["schemas"]
    assert set(schemas["UserIn"]["properties"]) == {"firstName", "homeAddress"}
    assert set(schemas["UserOut"]["properties"]) == {"firstName", "homeAddress", "userId"}
    assert "zipCode" in schemas["Address"]["properties"]    # nested, through the mixin
    assert schemas["UserIn"]["required"] == ["firstName"]


def test_operation_shape():
    spec = make().openapi()
    op = spec["paths"]["/api/users"]["post"]
    assert op["summary"] == "Create" and op["tags"] == ["users"]
    assert op["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/UserIn"}
    assert set(op["responses"]) == {"201", "404", "401"}
    assert op["responses"]["401"] == {"description": "Unauthorized"}
    assert op["responses"]["201"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/UserOut"}
    assert spec["tags"] == [{"name": "users"}]


def test_path_and_query_parameters():
    get = make().openapi()["paths"]["/api/users/{id}"]["get"]
    params = {p["name"]: p for p in get["parameters"]}
    assert params["id"]["in"] == "path" and params["id"]["schema"] == {"type": "integer"}
    assert params["pageSize"]["in"] == "query" and not params["pageSize"]["required"]
    assert "sortBy" in params
    assert get["responses"]["200"]["content"]["application/json"]["schema"]["type"] == "array"


def test_route_without_metadata_is_still_documented():
    spec = make().openapi()
    assert spec["paths"]["/plain"]["get"]["responses"] == {"200": {"description": "OK"}}


def test_docstring_is_the_default_summary():
    app = App()

    async def handler(request):
        """List things.

        More detail."""
    app.get("/x")(handler)
    op = app.openapi()["paths"]["/x"]["get"]
    assert op["summary"] == "List things." and op["description"] == "More detail."


def test_hidden_and_204_and_extra():
    app = App(openapi=OpenAPI(extra={"components": {"securitySchemes": {"b": {"type": "http", "scheme": "bearer"}}}}))
    app.get("/h", hidden=True)(ok)
    app.delete("/d", status=204, response=Err)(ok)
    spec = app.openapi()
    assert "/h" not in spec["paths"]
    assert "content" not in spec["paths"]["/d"]["delete"]["responses"]["204"]
    assert "securitySchemes" in spec["components"]


def test_bad_metadata_never_raises():
    class Weird:             # pydantic can't build a schema for this
        pass

    app = App()
    app.get("/w", response=Weird, request=Weird)(ok)
    app.get("/fine", response=UserOut)(ok)
    with pytest.warns(RuntimeWarning):
        spec = app.openapi()
    assert "UserOut" in spec["components"]["schemas"]
    assert "/w" in spec["paths"]


def test_unknown_doc_argument_is_a_typeerror_at_registration():
    with pytest.raises(TypeError):
        App().get("/x", respnse=UserOut)


def test_raw_json_schema_passthrough():
    app = App()
    app.post("/r", request={"type": "string"})(ok)
    schema = app.openapi()["paths"]["/r"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert schema == {"type": "string"}


@asynccontextmanager
async def running(app):
    task = asyncio.create_task(app.serve(host="127.0.0.1", port=PORT, grace=2))
    await asyncio.sleep(0.3)
    try:
        yield
    finally:
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(task, 5)


async def get(path):
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
    writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    data = await reader.read()
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), head.decode().lower(), body


def test_routes_are_served_and_not_in_the_document():
    asyncio.run(_test_routes_are_served_and_not_in_the_document())


async def _test_routes_are_served_and_not_in_the_document():
    app = make()
    async with running(app):
        status, head, body = await get("/openapi.json")
        assert status == 200 and "application/json" in head
        spec = json.loads(body)
        assert "/openapi.json" not in spec["paths"] and "/docs" not in spec["paths"]
        assert "/api/users" in spec["paths"]
        status, head, body = await get("/docs")
        assert status == 200 and "text/html" in head and b"/openapi.json" in body
        assert (await get("/redoc"))[0] == 404


def test_routes_can_be_moved_and_switched_off():
    asyncio.run(_test_routes_can_be_moved_and_switched_off())


async def _test_routes_can_be_moved_and_switched_off():
    app = make(openapi_url="/v1/spec.json", docs_url=None, redoc_url="/redoc")
    async with running(app):
        assert (await get("/v1/spec.json"))[0] == 200
        assert (await get("/openapi.json"))[0] == 404
        assert (await get("/docs"))[0] == 404
        status, _, body = await get("/redoc")
        assert status == 200 and b"/v1/spec.json" in body


def test_disabled_by_default():
    asyncio.run(_test_disabled_by_default())


async def _test_disabled_by_default():
    app = App()
    app.get("/x")(ok)
    async with running(app):
        assert (await get("/openapi.json"))[0] == 404
