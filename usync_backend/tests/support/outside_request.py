from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OutsideRequest:
    method: str
    host: str
    path: str
    headers: dict[str, str]  # names are lowercase
    body: bytes


@dataclass(frozen=True)
class OutsideResponse:
    status: int
    body: dict[str, Any]
    # Runs before the app gets this response. Async calls only.
    meanwhile: Callable[[], Awaitable[None]] | None = None
