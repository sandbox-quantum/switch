"""How the server's decision service names its default: the label people see
and the model, from its `/health` (`backends.default`, or the top-level
`model` of a service older than that list).

Settings → Message routing shows it, so a workspace admin can see which model
auto-route uses (`gateway/decision_settings.py`). Deciding a message never
reads it. A reading is kept for `SERVER_INFO_CACHE_SECONDS`, failures too, so
an admin clicking around the page does not probe the service on every
request; a service that cannot be read names nothing, and is logged.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ValidationError

from switch_core.decision.settings import ServerDefault
from switch_core.observability.health import (
    DECISION_TIMEOUT_SECONDS,
    decision_health_url,
)

logger = logging.getLogger(__name__)

SERVER_INFO_CACHE_SECONDS = 15.0
# A label or model name longer than this is cut: it is shown in a form.
_MAX_TEXT = 120


@dataclass(frozen=True)
class ServerDefaultInfo:
    """The server default as its service describes it; either is None when
    the service does not say."""

    label: str | None
    model: str | None


UNKNOWN = ServerDefaultInfo(label=None, model=None)


class _Entry(BaseModel):
    model: str | None = None
    label: str | None = None


class _Health(BaseModel):
    model: str | None = None
    backends: dict[str, _Entry] | None = None


def _text(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return value.strip()[:_MAX_TEXT]


def parse_health(content: bytes) -> ServerDefaultInfo:
    """The default in a `/health` body; raises ValueError for a body that is
    not the service's health."""
    try:
        health = _Health.model_validate_json(content)
    except ValidationError as error:
        first = error.errors()[0]
        raise ValueError(
            f"{error.error_count()} problem(s), first: {first['loc']} {first['msg']}"
        ) from error
    entry = (health.backends or {}).get("default")
    if entry is None:
        return ServerDefaultInfo(label=None, model=_text(health.model))
    return ServerDefaultInfo(
        label=_text(entry.label), model=_text(entry.model or health.model)
    )


async def read_server_info(
    client: httpx.AsyncClient, endpoint_url: str, api_key: str | None
) -> ServerDefaultInfo:
    """Read the service's `/health` once. Never raises: a service that cannot
    be read names nothing, with a warning."""
    url = decision_health_url(endpoint_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def unreadable(detail: str) -> ServerDefaultInfo:
        logger.warning(
            "Could not read which model the decision service at %s runs: %s. "
            "Settings → Message routing names none until it can be read.",
            url,
            detail,
        )
        return UNKNOWN

    try:
        response = await client.get(
            url, headers=headers, timeout=DECISION_TIMEOUT_SECONDS
        )
    except httpx.TimeoutException:
        return unreadable(f"no answer within {DECISION_TIMEOUT_SECONDS:.0f}s")
    except httpx.HTTPError as error:
        return unreadable(f"it could not be reached ({type(error).__name__})")
    if response.status_code != 200:
        return unreadable(
            f"its health check answered with status {response.status_code}"
        )
    try:
        return parse_health(response.content)
    except ValueError as error:
        return unreadable(f"its health check answered something else ({error})")


class ServerDefaultInfoReader:
    """The server default's description, read through a short cache; one
    reading at a time."""

    def __init__(
        self, *, server: ServerDefault, client: httpx.AsyncClient, cache_seconds: float
    ) -> None:
        self._server = server
        self._client = client
        self._cache_seconds = cache_seconds
        self._cached: tuple[float, ServerDefaultInfo] | None = None
        self._lock = asyncio.Lock()

    async def read(self) -> ServerDefaultInfo:
        endpoint = self._server.endpoint_url
        if endpoint is None:
            return UNKNOWN
        async with self._lock:
            now = time.monotonic()
            if self._cached is not None and self._cached[0] > now:
                return self._cached[1]
            info = await read_server_info(self._client, endpoint, self._server.api_key)
            self._cached = (time.monotonic() + self._cache_seconds, info)
            return info
