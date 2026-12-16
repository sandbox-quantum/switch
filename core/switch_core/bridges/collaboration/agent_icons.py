"""An agent's icon fetched for a platform that takes a picture uploaded
rather than a link to one: Mattermost's bots, Zulip's."""

from switch_core.outbound import OutboundPolicy, guarded_async_client

MAX_AGENT_ICON_BYTES = 5 * 1024 * 1024


async def fetch_agent_icon(url: str, policy: OutboundPolicy) -> bytes | None:
    """The icon's bytes, or None if it is larger than `MAX_AGENT_ICON_BYTES`.

    The one place Switch dereferences an agent's icon URL rather than handing
    it to a platform, so the fetch is bounded: only addresses the outbound
    policy allows, checked as the connection is made (validation at write
    time cannot see what a name resolves to later), no redirects, and a size
    ceiling enforced while reading rather than after."""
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
    return b"".join(chunks)
