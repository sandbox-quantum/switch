"""Operator override (`SLACK_API_BASE_URL`) for redirecting Slack Web API calls
to a local simulator in E2E runs.

Read once and cached per process, logged at WARNING level whenever active, and
refused for plain `http://` URLs whose host is not loopback so a stray test
setting cannot silently leak `xoxb-` tokens in cleartext.
"""

from __future__ import annotations

import functools
import ipaddress
import logging
import os
from typing import TypedDict
from urllib.parse import urlsplit

from slack_sdk.web.async_client import AsyncWebClient

logger = logging.getLogger(__name__)


class SlackClientKwargs(TypedDict, total=False):
    token: str
    base_url: str


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@functools.lru_cache(maxsize=1)
def slack_api_base_url() -> str | None:
    """Validated `SLACK_API_BASE_URL` (with trailing `/`), or `None` for production Slack."""
    raw = os.environ.get("SLACK_API_BASE_URL", "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            f"Invalid SLACK_API_BASE_URL {raw!r}: must be an http(s) URL with a host."
        )
    if parsed.scheme != "https" and not is_loopback_host(parsed.hostname):
        raise ValueError(
            f"Refusing non-HTTPS SLACK_API_BASE_URL {raw!r} for non-loopback host "
            f"{parsed.hostname!r}: Slack bot tokens must not be sent in cleartext."
        )
    normalized = raw if raw.endswith("/") else f"{raw}/"
    logger.warning(
        "SLACK_API_BASE_URL override is active: redirecting Slack Web API calls to %s",
        normalized,
    )
    return normalized


def slack_client_kwargs(token: str | None = None) -> SlackClientKwargs:
    """Keyword arguments for `AsyncWebClient(...)` honoring `SLACK_API_BASE_URL`."""
    kwargs: SlackClientKwargs = {}
    if token is not None:
        kwargs["token"] = token
    base_url = slack_api_base_url()
    if base_url is not None:
        kwargs["base_url"] = base_url
    return kwargs


def slack_web_client(token: str | None = None) -> AsyncWebClient:
    """Build an `AsyncWebClient` honoring `SLACK_API_BASE_URL` when set."""
    return AsyncWebClient(**slack_client_kwargs(token))
