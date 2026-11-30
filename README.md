# CyEngine

Async HTTP framework for Python with a Cython core.

```bash
pip install cyengine
```

```python
from cyengine import App, Request, Response


async def hello(request: Request) -> Response:
    return Response.text("Hello, world!")


app = App()
app.handle("GET", "/", hello)
app.run(port=8000)
```
