"""
OpenAPI document generation from explicit route metadata.

Nothing is inferred from handler signatures and nothing is validated at runtime: the metadata
only describes the API for the generated document. Every argument is optional, a route without
any still shows up (with a bare `200`), and a type that can't be turned into a schema is
skipped with a warning instead of breaking startup.

    class UserIn(CamelModel): ...
    class UserOut(CamelModel): ...

    app = App(openapi=OpenAPI(title="Users", version="1.0.0"))

    @app.post("/users", request=UserIn, response=UserOut, status=201, tags=["users"])
    async def create(request): ...

    app.openapi()       # the document as a dict
    # GET /openapi.json, GET /docs   (paths are configurable, None turns one off)

Models are described the way they go over the wire: aliases (`alias_generator=to_camel`
and the mixins that set it) are used in both directions, the same as `request.parse()`
accepts and `Response.json()` emits.
"""

import inspect
import re
import warnings
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, TypedDict

from cyengine.handler import Handler, HandlerFunc

_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
_PARAM = re.compile(r"<(?:(\w+):)?(\w+)>")
_REF = "#/components/schemas/{model}"
_BODY = "application/json"


class DocArgs(TypedDict, total=False):
    """Keyword arguments of `handle()`, `get()`, `post()`, ... — all optional."""

    request: Any
    """Body type (a pydantic model, `list[Model]`, ...) or a ready JSON Schema dict."""
    response: Any
    """Type of the success response body, same forms as `request`."""
    query: Any
    """A pydantic model (or schema dict) whose fields become query parameters."""
    status: int
    """Success status, 200 by default."""
    responses: dict[int, Any]
    """Other statuses: a type / schema dict for the body, a `str` for just a description."""
    summary: str
    description: str
    tags: list[str]
    operation_id: str
    deprecated: bool
    hidden: bool
    """Leave the route out of the document."""


@dataclass(slots=True)
class RouteDoc:
    request: Any = None
    response: Any = None
    query: Any = None
    status: int = 200
    responses: dict[int, Any] | None = None
    summary: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    operation_id: str | None = None
    deprecated: bool | None = None
    hidden: bool = False

    @classmethod
    def from_args(cls, args: DocArgs) -> "RouteDoc":
        unknown = args.keys() - cls.__slots__  # type: ignore[attr-defined]
        if unknown:
            raise TypeError(f"unknown documentation argument(s): {', '.join(sorted(unknown))}")
        return cls(**args)


@dataclass
class OpenAPI:
    """
    Document settings and where it is served. Pass to `App(openapi=...)`.
    Mutable: change a field or a path any time before the server starts.
    """

    title: str = "CyEngine API"
    version: str = "0.1.0"
    description: str | None = None
    servers: list[str | dict[str, Any]] | None = None
    tags: list[dict[str, Any]] | None = None
    """Tag descriptions. Tags used by routes but missing here are added automatically."""
    extra: dict[str, Any] = field(default_factory=dict)
    """Merged into the document root: `{"components": {"securitySchemes": ...}}`, `{"security": ...}`."""

    openapi_url: str | None = "/openapi.json"
    docs_url: str | None = "/docs"
    """Swagger UI. Needs `openapi_url`."""
    redoc_url: str | None = None
    """ReDoc. Off by default; needs `openapi_url`."""


# ── schemas ──────────────────────────────────────────────────────────────────

class _Schemas:
    """Collects every type used in the document and turns them into JSON Schemas in one go,
    so shared models land in `components/schemas` exactly once."""

    def __init__(self) -> None:
        self._keys: dict[tuple[int, str], str] = {}
        self._items: list[tuple[str, str, Any, Any]] = []   # key, mode, tp, core schema
        self._result: dict[str, Any] = {}
        self.components: dict[str, Any] = {}

    def add(self, tp: Any, mode: str) -> str | None:
        """Register a type; returns the key to look the schema up by later (None: skipped)."""
        if tp is None or isinstance(tp, dict):
            return None
        key = self._keys.get((id(tp), mode))
        if key is None:
            key = f"{len(self._keys)}"
            self._keys[(id(tp), mode)] = key
            try:
                from pydantic import TypeAdapter
                self._items.append((key, mode, tp, TypeAdapter(tp).core_schema))
            except Exception as exc:   # docs must never break the app
                _skip(tp, exc)
                key = None
        return key

    def generate(self) -> None:
        if not self._items:
            return
        # a type that can't be rendered mustn't take the others down: drop it first
        good = [(k, m, c) for k, m, tp, c in self._items if self._renders(k, m, tp, c)]
        if not good:
            return
        gen = _generator()
        try:
            mapping, defs = gen.generate_definitions([(k, m, c) for k, m, c in good])
        except Exception as exc:
            _skip("<schemas>", exc)
            return
        self._result = {k: mapping[(k, m)] for k, m, _ in good}
        self.components = dict(defs)

    @staticmethod
    def _renders(key: str, mode: str, tp: Any, core: Any) -> bool:
        try:
            _generator().generate_definitions([(key, mode, core)])
            return True
        except Exception as exc:
            _skip(tp, exc)
            return False

    def get(self, tp: Any, key: str | None) -> dict[str, Any]:
        if isinstance(tp, dict):
            return tp
        return self._result.get(key, {}) if key is not None else {}


def _generator() -> Any:
    from pydantic.json_schema import GenerateJsonSchema
    # by_alias: camelCase models are documented under their wire names, in both directions
    return GenerateJsonSchema(by_alias=True, ref_template=_REF)


def _skip(what: Any, exc: BaseException) -> None:
    warnings.warn(f"openapi: schema for {what!r} skipped: {exc}", RuntimeWarning, stacklevel=2)


# ── document ─────────────────────────────────────────────────────────────────

def _doc_of(handler: Handler) -> tuple[str | None, str | None]:
    """(summary, description) from the handler's docstring, if it has one."""
    handle = getattr(handler, "handle", None)
    text = inspect.getdoc(handle) if handle is not None else None
    if not text and not isinstance(handler, HandlerFunc):    # HandlerFunc's own docstring is not the user's
        text = inspect.getdoc(type(handler))
    if not text:
        return None, None
    summary, _, rest = text.partition("\n")
    return summary.strip() or None, rest.strip() or None


def _path_params(path: str) -> tuple[str, list[dict[str, Any]]]:
    """`/users/<int:id>` -> (`/users/{id}`, [parameter])."""
    params: list[dict[str, Any]] = []

    def repl(m: re.Match[str]) -> str:
        kind, name = m.groups()
        schema: dict[str, Any] = {"type": "integer"} if kind == "int" else {"type": "string"}
        param: dict[str, Any] = {"name": name, "in": "path", "required": True, "schema": schema}
        if kind == "path":
            param["description"] = "The rest of the path, slashes included."
        params.append(param)
        return "{" + name + "}"

    return _PARAM.sub(repl, path), params


def _status_text(code: int) -> str:
    try:
        return HTTPStatus(code).phrase
    except ValueError:
        return "Response"


def _query_params(schema: dict[str, Any], components: dict[str, Any]) -> list[dict[str, Any]]:
    ref = schema.get("$ref")
    if ref is not None:
        schema = components.get(ref.rsplit("/", 1)[-1], {})
    required = set(schema.get("required", ()))
    return [
        {"name": name, "in": "query", "required": name in required, "schema": prop}
        for name, prop in schema.get("properties", {}).items()
    ]


def build_openapi(
    config: OpenAPI,
    routes: list[tuple[str, str, Handler]],
    docs: dict[tuple[str, str], RouteDoc],
) -> dict[str, Any]:
    """
    The document for `routes` ((method, full path, handler)); `docs` is keyed by (method, path).
    Never raises because of a bad type in the metadata: that part is just left out.
    """
    schemas = _Schemas()
    entries: list[tuple[str, str, Handler, RouteDoc, dict[str, str | None]]] = []
    for method, path, handler in routes:
        if method.lower() not in _METHODS:
            continue
        doc = docs.get((method, path)) or RouteDoc()
        if doc.hidden:
            continue
        keys: dict[str, str | None] = {
            "request": schemas.add(doc.request, "validation"),
            "query": schemas.add(doc.query, "validation"),
            "response": schemas.add(doc.response, "serialization"),
        }
        for status, tp in (doc.responses or {}).items():
            if not isinstance(tp, str):
                keys[f"r{status}"] = schemas.add(tp, "serialization")
        entries.append((method, path, handler, doc, keys))
    schemas.generate()

    paths: dict[str, dict[str, Any]] = {}
    used_tags: list[str] = []
    for method, path, handler, doc, keys in entries:
        template, parameters = _path_params(path)
        if doc.query is not None:
            parameters += _query_params(schemas.get(doc.query, keys["query"]), schemas.components)

        op: dict[str, Any] = {}
        summary, description = _doc_of(handler)
        summary, description = doc.summary or summary, doc.description or description
        if summary:
            op["summary"] = summary
        if description:
            op["description"] = description
        if doc.tags:
            op["tags"] = list(doc.tags)
            used_tags += [t for t in doc.tags if t not in used_tags]
        if doc.operation_id:
            op["operationId"] = doc.operation_id
        if doc.deprecated:
            op["deprecated"] = True
        if parameters:
            op["parameters"] = parameters
        if doc.request is not None:
            op["requestBody"] = {"required": True, "content": {
                _BODY: {"schema": schemas.get(doc.request, keys["request"])}}}

        responses: dict[str, Any] = {}
        for status, tp in (doc.responses or {}).items():
            if isinstance(tp, str):
                responses[str(status)] = {"description": tp}
            else:
                responses[str(status)] = _response(
                    status, tp, schemas.get(tp, keys.get(f"r{status}")))
        ok = _response(doc.status, doc.response, schemas.get(doc.response, keys["response"]))
        responses = {str(doc.status): ok, **responses}
        op["responses"] = responses

        paths.setdefault(template, {})[method.lower()] = op

    info: dict[str, Any] = {"title": config.title, "version": config.version}
    if config.description:
        info["description"] = config.description
    spec: dict[str, Any] = {"openapi": "3.1.0", "info": info, "paths": paths}
    if config.servers:
        spec["servers"] = [{"url": s} if isinstance(s, str) else s for s in config.servers]
    tags = list(config.tags or [])
    declared = {t.get("name") for t in tags}
    tags += [{"name": t} for t in used_tags if t not in declared]
    if tags:
        spec["tags"] = tags
    if schemas.components:
        spec["components"] = {"schemas": schemas.components}
    return _merge(spec, config.extra)


def _response(status: int, tp: Any, schema: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"description": _status_text(status)}
    if tp is not None and status not in (204, 304):
        out["content"] = {_BODY: {"schema": schema}}
    return out


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Deep merge: `extra` wins on scalars, dicts are merged key by key."""
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


# ── UI pages ─────────────────────────────────────────────────────────────────

def swagger_html(title: str, spec_url: str) -> str:
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{_esc(title)}</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
</head><body><div id="ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>SwaggerUIBundle({{url: {_js(spec_url)}, dom_id: "#ui"}});</script>
</body></html>"""


def redoc_html(title: str, spec_url: str) -> str:
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{_esc(title)}</title></head>
<body><redoc spec-url="{_esc(spec_url)}"></redoc>
<script src="https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"></script>
</body></html>"""


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def _js(s: str) -> str:
    import json
    return json.dumps(s).replace("<", "\\u003c")


__all__ = ["OpenAPI", "RouteDoc", "DocArgs", "build_openapi"]
