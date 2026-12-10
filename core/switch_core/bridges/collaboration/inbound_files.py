"""Reading a file a platform message carries without holding more of it than
the bridge takes (`PlatformAdapter.download_inbound_file`)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator


class FileTooLarge(Exception):
    """A file over the size a bridge relays, with the reason the room is
    told."""


def too_large(size: int, limit: int) -> FileTooLarge:
    return FileTooLarge(f"{size} bytes exceeds the {limit} byte limit")


def over_limit(limit: int) -> FileTooLarge:
    return FileTooLarge(f"more than {limit} bytes, over the {limit} byte limit")


async def read_capped(chunks: AsyncIterator[bytes], limit: int) -> bytes:
    """The bytes of `chunks`, raising `FileTooLarge` as soon as they pass
    `limit`, so a file over it is never held whole."""
    data = bytearray()
    async for chunk in chunks:
        data.extend(chunk)
        if len(data) > limit:
            raise over_limit(limit)
    return bytes(data)


def read_capped_sync(chunks: Iterator[bytes], limit: int) -> bytes:
    """`read_capped` for a blocking reader."""
    data = bytearray()
    for chunk in chunks:
        data.extend(chunk)
        if len(data) > limit:
            raise over_limit(limit)
    return bytes(data)
