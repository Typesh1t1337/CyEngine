from typing import Any

class TrieNode:
    children: dict[str, TrieNode]
    param_child: TrieNode | None
    param_name: str
    param_type: int
    handlers: dict[str, Any] | None
    """None — intermediate node."""

class Router:
    """
    Trie-based HTTP router.

        router = Router()
        router.add("GET", "/users/<int:id>", my_handler)
        handler, params = router.match("GET", "/users/42")   # params = {"id": 42}
    """

    def add(self, method: str, path: str, handler: object) -> None: ...
    def match(self, method: str, path: str) -> tuple[Any, dict[str, Any]]:
        """Return (handler, params); raises RouterNotFound or MethodNotAllowed."""

    def allowed(self, path: str) -> list[str]:
        """HTTP methods registered for a path (for the Allow header)."""

    def get(self, path: str, handler: object) -> None: ...
    def post(self, path: str, handler: object) -> None: ...
    def put(self, path: str, handler: object) -> None: ...
    def delete(self, path: str, handler: object) -> None: ...
    def patch(self, path: str, handler: object) -> None: ...
    def routes(self) -> list[tuple[str, str, Any]]:
        """All registered routes as (method, path, handler)."""
