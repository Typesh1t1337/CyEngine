from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Limits:
    """
    Server limits. None — unlimited.

    max_header_size    — URL + all headers, bytes. Exceeded → 431.
    max_body_size      — request body, bytes. Exceeded → 413 (by Content-Length
                         before the body is read, for chunked — as data arrives).
    read_timeout       — seconds from the first byte of a request to the full request
                         (slowloris protection). Expired → 408.
    keepalive_timeout  — idle seconds on a keep-alive connection. Expired → closed silently.
    handler_timeout    — seconds to run the handler (with middleware). Expired → 503.
    """

    max_header_size: Optional[int] = 64 * 1024
    max_body_size: Optional[int] = 1024 * 1024
    read_timeout: Optional[float] = 30.0
    keepalive_timeout: Optional[float] = 75.0
    handler_timeout: Optional[float] = 30.0
