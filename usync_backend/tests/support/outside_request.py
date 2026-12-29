from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OutsideRequest:
    method: str
    host: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]  # names are lowercase
    body: bytes


@dataclass(frozen=True)
class OutsideResponse:
    status: int
    body: dict[str, Any] | list[Any]
    # Runs before the app gets this response. Async calls only.
    before_response: Callable[[], Awaitable[None]] | None = None
