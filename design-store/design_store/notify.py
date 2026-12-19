"""Telling Switch an item changed: `POST /plugins/v1/items/changed`, signed
with the plug-in's secret over the timestamp and the body, so Switch can
refuse a forged or replayed notice."""

import hashlib
import hmac
import json
import time
from typing import Any, Protocol

import httpx

CHANGED_PATH = "/plugins/v1/items/changed"


class SwitchNotTold(Exception):
    """Switch did not accept a change notice; the message says what it answered."""


class Notifier(Protocol):
    async def changed(
        self, *, item: str, revision: int, summary: dict[str, Any]
    ) -> None: ...


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    digest = hmac.new(
        secret, timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    return f"v1={digest}"


class SwitchNotifier:
    def __init__(self, *, switch_url: str, plugin: str, secret: bytes) -> None:
        """`plugin` is how Switch knows the store: its registration's id, or its declared slug."""
        self.url = switch_url + CHANGED_PATH
        self.plugin = plugin
        self.secret = secret

    async def changed(
        self, *, item: str, revision: int, summary: dict[str, Any]
    ) -> None:
        body = json.dumps(
            {"item": item, "revision": revision, "summary": summary},
            separators=(",", ":"),
        ).encode()
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Switch-Plugin": self.plugin,
            "X-Switch-Timestamp": timestamp,
            "X-Switch-Signature": sign(self.secret, timestamp, body),
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(self.url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise SwitchNotTold(f"Could not reach Switch at {self.url}: {exc}") from exc
        if response.status_code != 200:
            raise SwitchNotTold(
                f"Switch answered the change notice with {response.status_code}: {response.text[:300]}"
            )
