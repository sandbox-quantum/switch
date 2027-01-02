"""Admission, concurrency, rate-limit, and body-timeout guard for `/apps/*`.

Hosted screens (`/apps/{tenant}/{slug}/...`), kept-store routes
(`/apps/v1/kept/...`), item files (`/apps/v1/files/...`), publish
(`/apps/v1/packages`), and relay (`/apps/v1/relay/...`) are mounted on the root
FastAPI app outside `/gateway`, so they do not pass through `GatewayAdmission`.
This lightweight ASGI middleware puts a dedicated ceiling on `/apps/` traffic
so an apps spike or slow upload cannot starve core chat, agent, or DB pool
capacity:

- Per-pod in-flight request ceiling (`max_concurrent`, default 12 — <=30% of
  the DB pool).
- Separate upload concurrency ceiling (`max_uploads`, default 3) for `POST`
  and `PUT` package/file bodies.
- Per-client-IP token-bucket rate limiter (`rate_per_second`, `burst`) with
  bounded state eviction.
- Body-arrival timeout (`body_timeout_s`, default 60s) wrapping ASGI `receive`
  for uploads.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

_APPS_PREFIX = "/apps/"
_MAX_BUCKETS = 4096


def _client_key(scope: Scope) -> str:
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, v in (scope.get("headers") or [])
    }
    forwarded = headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    client = scope.get("client")
    if client and isinstance(client[0], str):
        return client[0]
    return "unknown"


async def _send_json(
    send: Send, status: int, detail: str, *, retry_after: int | None = None
) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
    ]
    if retry_after is not None:
        headers.append((b"retry-after", str(retry_after).encode("ascii")))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class AppsAdmissionMiddleware:
    """ASGI admission control for all `/apps/*` routes on the root FastAPI app."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_concurrent: int = 12,
        max_uploads: int = 3,
        rate_per_second: float = 30.0,
        burst: int = 60,
        body_timeout_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._app = app
        self._max_concurrent = max(1, max_concurrent)
        self._max_uploads = max(1, max_uploads)
        self._rate = max(0.1, rate_per_second)
        self._burst = max(1, burst)
        self._body_timeout_s = max(1.0, body_timeout_s)
        self._clock = clock
        self._in_flight = 0
        self._uploads_in_flight = 0
        self._buckets: dict[str, tuple[float, float]] = {}

    def _allow_rate(self, key: str) -> bool:
        now = self._clock()
        if len(self._buckets) >= _MAX_BUCKETS and key not in self._buckets:
            # Evict stale buckets first; fallback to oldest entry.
            cutoff = now - (self._burst / self._rate) * 2
            stale = [k for k, (_, ts) in self._buckets.items() if ts < cutoff]
            for k in stale[: _MAX_BUCKETS // 2]:
                self._buckets.pop(k, None)
            if len(self._buckets) >= _MAX_BUCKETS:
                oldest = next(iter(self._buckets))
                self._buckets.pop(oldest, None)
        tokens, last = self._buckets.get(key, (float(self._burst), now))
        tokens = min(float(self._burst), tokens + max(0.0, now - last) * self._rate)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1.0, now)
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if not path.startswith(_APPS_PREFIX):
            await self._app(scope, receive, send)
            return

        client_key = _client_key(scope)
        if not self._allow_rate(client_key):
            await _send_json(
                send,
                429,
                "Too many requests to Switch Apps. Slow down and try again.",
                retry_after=1,
            )
            return

        method = (scope.get("method") or "GET").upper()
        is_upload = method in ("POST", "PUT")

        if self._in_flight >= self._max_concurrent:
            await _send_json(
                send,
                503,
                "Switch Apps is busy right now. Please retry shortly.",
                retry_after=1,
            )
            return
        if is_upload and self._uploads_in_flight >= self._max_uploads:
            await _send_json(
                send,
                503,
                "Too many concurrent app uploads on this server. Please retry shortly.",
                retry_after=2,
            )
            return

        self._in_flight += 1
        if is_upload:
            self._uploads_in_flight += 1
        try:
            wrapped_receive = receive
            if is_upload:
                deadline = self._clock() + self._body_timeout_s

                async def timed_receive() -> Message:
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        raise TimeoutError("Upload body timed out")
                    return await asyncio.wait_for(receive(), timeout=remaining)

                wrapped_receive = timed_receive

            try:
                await self._app(scope, wrapped_receive, send)
            except TimeoutError:
                await _send_json(
                    send,
                    408,
                    "The upload timed out before completing.",
                )
        finally:
            self._in_flight -= 1
            if is_upload:
                self._uploads_in_flight -= 1
