"""An agent's icon fetched for a platform that takes a picture uploaded
rather than a link to one: Mattermost's bots, Zulip's."""

import asyncio

import httpx

from switch_core.outbound import OutboundPolicy, guarded_async_client

MAX_AGENT_ICON_BYTES = 5 * 1024 * 1024
# The longest a fetch takes in all: each read waits 10s at most, but a host
# sending a byte at a time would otherwise hold it for hours.
FETCH_DEADLINE_SECONDS = 30.0


async def fetch_agent_icon(url: str, policy: OutboundPolicy) -> bytes | None:
    """The icon's bytes, or None if it is larger than `MAX_AGENT_ICON_BYTES`.

    The one place Switch dereferences an agent's icon URL rather than handing
    it to a platform, so the fetch is bounded: only addresses the outbound
    policy allows, checked as the connection is made (validation at write
    time cannot see what a name resolves to later), no redirects, and a size
    ceiling enforced while reading rather than after, and a deadline on the
    whole fetch (`FETCH_DEADLINE_SECONDS`), past which it is `httpx.ReadTimeout`."""
    try:
        async with asyncio.timeout(FETCH_DEADLINE_SECONDS):
            async with guarded_async_client(
                policy, follow_redirects=False, timeout=10.0
            ) as client:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_AGENT_ICON_BYTES:
                            return None
                        chunks.append(chunk)
    except TimeoutError as exc:
        raise httpx.ReadTimeout(
            f"the icon took longer than {FETCH_DEADLINE_SECONDS:g}s to fetch"
        ) from exc
    return b"".join(chunks)
