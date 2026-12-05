<div align="center">

# ⚡ CyEngine

**A fast async HTTP framework for Python with a Cython core.**

No ASGI layer and nothing hidden: your handler gets the request,
returns a response, and Cython does the hot path.

[![PyPI](https://img.shields.io/pypi/v/cyengine?color=blue)](https://pypi.org/project/cyengine/)
[![Python](https://img.shields.io/pypi/pyversions/cyengine)](https://pypi.org/project/cyengine/)
[![Wheels](https://github.com/Typesh1t1337/CyEngine/actions/workflows/wheels.yml/badge.svg)](https://github.com/Typesh1t1337/CyEngine/actions/workflows/wheels.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**~88 000 req/s on a single core · 3.8× FastAPI · flat routing at 1 000+ routes**

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/benchmark-dark.svg">
  <img alt="CyEngine vs FastAPI: 87 887 vs 23 035 req/s on GET /health, 83 994 vs 702 on route #1000, 74 191 vs 690 on 404" src="docs/benchmark-light.svg" width="820">
</picture>

</div>

---

```python
from cyengine import App, Request, Response

app = App()

@app.get("/hello/<str:name>")
async def hello(request: Request) -> Response:
    return Response.json({"hello": request.path_params["name"]})

app.run(port=8000)
```

```bash
pip install "cyengine[uvloop,pydantic]"
```

## 📊 Benchmarks

One worker process, `uvloop`, 128 connections, [bombardier](https://github.com/codesenberg/bombardier), 10 s per scenario.
FastAPI is tuned for its best result: `uvloop` + `httptools`, access log off, typed return values (pydantic-core fast path).

| Scenario | CyEngine | FastAPI | |
|---|---:|---:|---:|
| `GET /health` (empty 204) | **87 900** req/s | 23 000 req/s | **3.8×** |
| p50 / p99 latency | **1.27 / 3.43 ms** | 5.47 / 10.28 ms | |
| Route #1000 of 1000 | **84 000** req/s | 702 req/s | **120×** |
| 404 among 1000 routes | **74 200** req/s | 690 req/s | **108×** |

<sub>Measured on a MacBook Air (Apple Silicon). Numbers depend on hardware — <b>reproduce them yourself</b> with the
scripts in <a href="loadtest/"><code>loadtest/</code></a>; both apps implement the exact same 37 scenarios.</sub>

<details>
<summary><b>Full CyEngine run: every scenario in <code>loadtest/</code></b></summary>

| Group | Scenario | req/s | p50 | p99 |
|---|---|---:|---:|---:|
| baseline | plaintext | 84 446 | 1.34 ms | 4.00 ms |
| baseline | JSON | 80 529 | 1.40 ms | 4.85 ms |
| baseline | empty 204 | 84 450 | 1.32 ms | 4.93 ms |
| router | `<int:id>` | 81 969 | 1.41 ms | 3.48 ms |
| router | `<str:slug>` | 82 689 | 1.40 ms | 3.04 ms |
| router | `<path:rest>` | 82 709 | 1.41 ms | 3.01 ms |
| router | 4 segments, 3 params | 81 107 | 1.45 ms | 3.04 ms |
| router | route #1000 of 1000 | 82 099 | 1.42 ms | 4.03 ms |
| router | 404 | 71 532 | 1.70 ms | 3.89 ms |
| query | raw dict | 79 688 | 1.51 ms | 3.07 ms |
| query | parsed into a pydantic model | 72 736 | 1.70 ms | 3.39 ms |
| body | POST raw bytes | 77 541 | 1.50 ms | 3.67 ms |
| body | POST JSON | 74 249 | 1.59 ms | 3.76 ms |
| body | POST + pydantic validation | 66 330 | 1.86 ms | 3.79 ms |
| body | POST invalid → 422 | 38 433 | 3.30 ms | 6.62 ms |
| headers | read headers | 79 887 | 1.46 ms | 3.12 ms |
| headers | cookies + `Set-Cookie` | 75 003 | 1.62 ms | 3.27 ms |
| payload | 1 KB | 82 521 | 1.40 ms | 3.37 ms |
| payload | 16 KB | 74 241 | 1.64 ms | 3.40 ms |
| payload | 64 KB | 62 723 | 1.96 ms | 4.01 ms |
| payload | 256 KB | 34 880 | 3.58 ms | 7.64 ms |
| payload | 1 MB (≈14 GB/s) | 13 525 | 9.28 ms | 13.86 ms |
| errors | `HTTPError(418)` | 72 894 | 1.65 ms | 3.69 ms |
| errors | `NotFound` | 76 320 | 1.55 ms | 4.06 ms |
| errors | custom `error_handler` | 79 291 | 1.47 ms | 4.04 ms |

I/O-bound handlers (`await asyncio.sleep`, 128 connections; the ceiling is 128 ÷ delay):
1 ms → 49 674 req/s, 10 ms → 8 842 (ceiling 12 800), 50 ms → 2 363 (ceiling 2 560).
CPU-bound handlers block the event loop as in any asyncio server, so run one process per core.

</details>

**Why the routing gap?** Starlette (and so FastAPI) tries routes one by one against regexes, so the last route
and every 404 pay for all the routes before them. CyEngine matches path segments in a prefix tree written in Cython,
so lookup time doesn't grow with the number of routes.

## ✨ Features

- **Cython hot path**: HTTP parsing ([httptools](https://github.com/MagicStack/httptools)), a prefix-tree router, request/response objects and serialization.
- **Fast JSON** through [orjson](https://github.com/ijl/orjson); pydantic models serialize straight through pydantic-core.
- **Validation**: `request.parse(Model)` and `request.parse_query(Model)` with pydantic v2. Invalid input becomes a `422` with error details, no boilerplate.
- **Groups with their own middleware**: `/api/v1` with auth, `/admin` with something else. A middleware is a plain function.
- **Class-based handlers**: any object with `async def handle(request)`. Dependencies go through `__init__`, no DI magic.
- **Secure defaults**: size limits and timeouts are on out of the box (slowloris → `408`, big body → `413`, huge headers → `431`, stuck handler → `503`).
- **Graceful shutdown**: on SIGTERM, in-flight requests finish before the process exits.
- **Multi-core**: `SO_REUSEPORT` lets you run one process per core on the same port.
- **Typed**: ships `py.typed` and `.pyi` stubs for the Cython core.
- **Prebuilt wheels** for Linux, macOS and Windows, Python 3.11–3.14. No compiler needed.

## 🚀 A real-world example

```python
from pydantic import BaseModel, Field

from cyengine import App, NotFound, Request, Response
from cyengine.handler import Handler, HandlerFunc
from cyengine.middleware import access_log, cors, recover


class CreateUser(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    email: str


def auth(next: Handler) -> Handler:
    async def handle(request: Request) -> Response:
        if request.header("authorization") != "Bearer secret":
            return Response.json({"error": "unauthorized"}, status=401)
        request.state["user_id"] = 42
        return await next.handle(request)
    return HandlerFunc(handle)


class UserHandler:
    """Class-based handler: dependencies come in through the constructor."""
    def __init__(self, db: dict[int, dict]) -> None:
        self.db = db

    async def handle(self, request: Request) -> Response:
        user = self.db.get(request.path_params["id"])
        if user is None:
            raise NotFound("user not found")          # → 404 JSON
        return Response.json(user)


async def create_user(request: Request) -> Response:
    user = request.parse(CreateUser)                   # invalid body → 422
    return Response.json({"id": 1, **user.model_dump()}, status=201)


db = {1: {"id": 1, "name": "Ann"}}

app = App()
app.use(recover, access_log(), cors(allow_origins=["https://example.com"]))

api = app.group("/api/v1", auth)                       # middleware only for this group
api.handle("GET", "/users/<int:id>", UserHandler(db))
api.handle("POST", "/users", create_user)

app.run(port=8000)
```

Path parameters: `<int:id>` (converted to `int`), `<str:slug>` (a single segment), `<path:rest>` (the rest of the path, slashes included).

## 📖 OpenAPI

The document is generated once, from metadata you pass explicitly when registering a route. Nothing is
inferred from handler code and nothing is validated at runtime: it only describes the API. Every argument is optional.

```python
from cyengine import App, OpenAPI

app = App(openapi=OpenAPI(title="Users", version="1.0.0"))      # off unless you pass it

@app.post("/users", request=UserIn, response=UserOut, status=201,
          responses={404: ErrorOut, 401: "Unauthorized"}, tags=["users"])
async def create_user(request): ...

api = app.group("/api")
api.handle("GET", "/users/<int:id>", handler, response=UserOut, query=PageQuery)
```

- Served at `/openapi.json` and Swagger UI at `/docs`. Move them or turn them off:
  `OpenAPI(openapi_url="/spec.json", docs_url=None, redoc_url="/redoc")`.
- Models are described under their wire names, so `alias_generator=to_camel` and mixins that set it work
  for nested models, lists and both directions (`firstName`, not `first_name`).
- A type that can't be turned into a schema is skipped with a `RuntimeWarning`; startup never fails because of docs.
- `summary` / `description` default to the handler's docstring. `hidden=True` leaves a route out.
  `OpenAPI(extra={...})` merges anything (e.g. `securitySchemes`) into the root.
- `app.openapi()` returns the document as a dict, e.g. to write it to a file in CI.

## 🛡️ Production defaults

Every limit can be changed or turned off (`None`) through `App(limits=Limits(...))`:

| Limit | Default | When exceeded |
|---|---|---|
| `max_header_size` | 64 KB | `431` |
| `max_body_size` | 1 MB | `413` (checked against `Content-Length` and chunked bodies) |
| `read_timeout` | 30 s | `408`, which protects against slowloris |
| `keepalive_timeout` | 75 s | idle connection is closed |
| `handler_timeout` | 30 s | `503`, the handler is cancelled |

```python
from cyengine import App, Limits

app = App(limits=Limits(max_body_size=10 * 1024 * 1024, handler_timeout=5.0))
```

`loadtest/reliability.py` attacks a running server with slowloris, slow readers, fuzzed HTTP, mass disconnects,
connection floods, a soak test and SIGTERM under load, then reports PASS/FAIL for each check.

## 🔬 Reproduce the numbers

```bash
git clone https://github.com/Typesh1t1337/CyEngine && cd CyEngine
pip install -e ".[uvloop,pydantic]" fastapi "uvicorn[standard]"
go install github.com/codesenberg/bombardier@latest

python loadtest/app.py --port 8000 &            # CyEngine
python loadtest/fastapi_app.py --port 8001 &    # FastAPI, same routes

python loadtest/run.py --url http://127.0.0.1:8000 --csv cyengine.csv
python loadtest/run.py --url http://127.0.0.1:8001 --csv fastapi.csv
```

Run the load generator on other cores or another machine. Otherwise the client competes with the server for CPU
and you end up measuring bombardier.

## 🤔 Is it for me?

**Yes**, if you're building JSON APIs or microservices and want maximum throughput per core, explicit code you can
read in an afternoon, and pydantic validation without a framework wrapped around it.

**Not yet**, if you need: the ASGI ecosystem (CyEngine runs its own server and isn't an ASGI app), WebSockets,
or HTTP/2. These are on the roadmap, and contributions are welcome.

## 🗺️ Roadmap

- [x] OpenAPI schema generation from pydantic models
- [ ] WebSockets
- [ ] Streaming responses and file serving (`sendfile`)
- [ ] Built-in multi-worker launcher (`--workers N`)
- [ ] Docs site

Have an idea or a use case? [Open an issue](https://github.com/Typesh1t1337/CyEngine/issues). Feedback shapes the roadmap.

## 🤝 Contributing

```bash
git clone https://github.com/Typesh1t1337/CyEngine && cd CyEngine
pip install -e ".[uvloop,pydantic]" pytest
python setup.py build_ext --inplace   # rebuild after editing .pyx files
pytest tests -q
```

Bug reports, benchmarks on your own hardware and PRs are all welcome.
If CyEngine saved you some milliseconds, a ⭐ helps other people find it.

<a href="https://star-history.com/#Typesh1t1337/CyEngine&Date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=Typesh1t1337/CyEngine&type=Date&theme=dark">
    <img alt="Star history" src="https://api.star-history.com/svg?repos=Typesh1t1337/CyEngine&type=Date" width="600">
  </picture>
</a>

## 📄 License

[MIT](LICENSE) © 2026 Arnur