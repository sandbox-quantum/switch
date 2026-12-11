"""How much file data one post, one sender and one workspace may store.

A file's bytes are stored in the database every workspace shares
(`MediaBlob`), and kept as long as a message refers to them. `SendLimits`
counts a post with files as one message whatever it carries, so this holds
the bytes to limits of their own, checked where a post's files enter Switch
and before any of them is stored (`MediaLimits.admit`):

- a post carries at most `files_per_post` files and `bytes_per_post` bytes;
- a sender stores at most `sender_bytes_burst` at once, then
  `sender_bytes_per_second`, a token bucket per sender in this process's
  memory, as the message rate is;
- a workspace stores at most `workspace_quota_bytes` in all, counted in the
  database so every process sees the same total. A post that would pass it is
  refused, and nothing stored is deleted: deleting rooms, or a retention
  window, frees space once the retention pass has swept the files nothing
  refers to any more. The total is read once per `RECOUNT_AFTER`, or
  `RECOUNT_NEAR_QUOTA` once near the quota, with this process's own posts
  added on top, so a burst of posts with files is not a burst of sums over
  the workspace's files.

Each refusal says which limit, and is a `MessageRefused`, so every path that
tells a sender why a message was refused tells this too. The total a
workspace was found storing is kept for the operators' gauges
(`readings`); its name goes in a log line once it nears the quota, since
dashboards carry no workspace's identity.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import require_tenant_id
from switch_core.db.stores.media_store import MediaStore
from switch_core.delivery.send_limits import MessageRefused, SendRateLimited
from switch_core.observability.catalogue import (
    MEDIA_STORED_BYTES_LARGEST,
    MEDIA_WORKSPACES_NEAR_QUOTA,
    MESSAGES_REFUSED,
)
from switch_core.observability.metrics import GaugeReading, metrics

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

logger = logging.getLogger(__name__)

# Past this share of its quota, a workspace is named in the log and counted
# in the near-quota gauge.
NEAR_QUOTA = 0.8
# How long a workspace's stored total is trusted, with what this process has
# stored since added on top, before it is read again; and how long once the
# workspace is past `NEAR_QUOTA`, where other processes' posts matter more.
RECOUNT_AFTER = 60.0
RECOUNT_NEAR_QUOTA = 1.0
_MIB = 1024 * 1024


def _size(n: int) -> str:
    return f"{n / _MIB:,.1f} MiB"


class MediaPostTooLarge(MessageRefused, ValueError):
    reason = "media_post_too_large"


class MediaRateLimited(SendRateLimited):
    """A sender past their bytes allowance. A `SendRateLimited`, so every
    path that answers a fast sender 429 answers this the same way."""

    reason = "media_rate_limited"

    def __init__(self, *, retry_after: float, first: bool, message: str) -> None:
        MessageRefused.__init__(self, message)
        self.retry_after = retry_after
        self.first = first


class WorkspaceMediaFull(MessageRefused, ValueError):
    reason = "media_quota"


@dataclass
class _Stored:
    bytes: int
    read_at: float


@dataclass
class _Bucket:
    tokens: float
    updated: float
    refused: bool = False


class MediaLimits:
    """The limits one process holds every post's files to. One per process,
    owned by the router (`MessageRouter.media_limits`)."""

    def __init__(
        self,
        *,
        files_per_post: int,
        bytes_per_post: int,
        sender_bytes_burst: int,
        sender_bytes_per_second: float,
        workspace_quota_bytes: int,
        clock: Callable[[], float],
    ) -> None:
        self.files_per_post = files_per_post
        self.bytes_per_post = bytes_per_post
        self._burst = sender_bytes_burst
        self._per_second = sender_bytes_per_second
        self.workspace_quota_bytes = workspace_quota_bytes
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._media = MediaStore()
        # What each workspace stores, as last read plus what this process
        # has stored there since.
        self._stored: dict[str, _Stored] = {}

    @classmethod
    def from_config(
        cls, config: SwitchConfig, *, clock: Callable[[], float]
    ) -> MediaLimits:
        return cls(
            files_per_post=config.media_max_files_per_post,
            bytes_per_post=config.media_max_bytes_per_post,
            sender_bytes_burst=config.media_sender_bytes_burst,
            sender_bytes_per_second=config.media_sender_bytes_per_hour / 3600,
            workspace_quota_bytes=config.workspace_media_quota_bytes,
            clock=clock,
        )

    async def admit(
        self,
        session: AsyncSession,
        sender: str,
        sizes: Sequence[int],
        *,
        actor: str,
    ) -> None:
        """Let `sender` store a post's files, of `sizes` bytes, in the bound
        workspace, or raise why not: `MediaPostTooLarge`, `WorkspaceMediaFull`
        or `MediaRateLimited`. The allowance is drawn from last, so a post
        refused for its size or the quota costs none of it."""
        try:
            self.check_post(sizes)
            await self.check_quota(session, sum(sizes))
            self._take(sender, sum(sizes))
            self._stored[require_tenant_id()].bytes += sum(sizes)
        except MessageRefused as refused:
            metrics().increment(
                MESSAGES_REFUSED, {"reason": refused.reason, "actor": actor}
            )
            raise

    def check_post(self, sizes: Sequence[int]) -> None:
        if len(sizes) > self.files_per_post:
            raise MediaPostTooLarge(
                f"This post has {len(sizes)} files, and Switch takes at most "
                f"{self.files_per_post} in one post. Send them in several posts."
            )
        total = sum(sizes)
        if total > self.bytes_per_post:
            raise MediaPostTooLarge(
                f"This post's files come to {_size(total)}, and Switch takes at "
                f"most {_size(self.bytes_per_post)} in one post. Send them in "
                "several posts."
            )

    async def check_quota(self, session: AsyncSession, adding: int) -> None:
        tenant_id = require_tenant_id()
        stored = await self._stored_bytes(session, tenant_id)
        if stored + adding > self.workspace_quota_bytes:
            raise WorkspaceMediaFull(
                f"This workspace already stores {_size(stored)} of files, and its "
                f"quota is {_size(self.workspace_quota_bytes)} "
                "(WORKSPACE_MEDIA_QUOTA_BYTES), so these files are not stored. "
                "Deleting rooms that hold files frees space once Switch has "
                "swept them, within a day."
            )

    def _take(self, sender: str, nbytes: int) -> None:
        now = self._clock()
        bucket = self._buckets.get(sender)
        if bucket is None:
            self._forget_full(now)
            bucket = self._buckets[sender] = _Bucket(tokens=self._burst, updated=now)
        else:
            bucket.tokens = min(
                self._burst, bucket.tokens + (now - bucket.updated) * self._per_second
            )
            bucket.updated = now
        if bucket.tokens >= self._burst:
            bucket.refused = False
        if bucket.tokens >= nbytes:
            bucket.tokens -= nbytes
            return
        first = not bucket.refused
        bucket.refused = True
        retry_after = (min(nbytes, self._burst) - bucket.tokens) / self._per_second
        wait = max(1, math.ceil(retry_after))
        raise MediaRateLimited(
            retry_after=retry_after,
            first=first,
            message=(
                "Files are coming faster than Switch stores from one sender "
                f"({_size(self._burst)} at once, then "
                f"{_size(round(self._per_second * 3600))} an hour). Wait {wait} "
                f"second{'s' if wait != 1 else ''} and send them again."
            ),
        )

    def _forget_full(self, now: float) -> None:
        """Drop the senders whose allowance has refilled, once there are
        many: a full bucket is what a new sender gets anyway."""
        if len(self._buckets) < 10_000:
            return
        refill = self._burst / self._per_second
        self._buckets = {
            sender: bucket
            for sender, bucket in self._buckets.items()
            if now - bucket.updated < refill
        }

    async def _stored_bytes(self, session: AsyncSession, tenant_id: str) -> int:
        now = self._clock()
        near = NEAR_QUOTA * self.workspace_quota_bytes
        held = self._stored.get(tenant_id)
        if held is not None:
            trusted_for = RECOUNT_NEAR_QUOTA if held.bytes >= near else RECOUNT_AFTER
            if now - held.read_at < trusted_for:
                return held.bytes
        before = held.bytes if held is not None else 0
        stored = await self._media.stored_bytes(session)
        self._stored[tenant_id] = _Stored(bytes=stored, read_at=now)
        if stored >= near > before:
            logger.warning(
                "Workspace %s stores %s of files, past %.0f%% of its %s quota",
                tenant_id,
                _size(stored),
                NEAR_QUOTA * 100,
                _size(self.workspace_quota_bytes),
            )
        return stored

    def readings(self) -> Iterable[GaugeReading]:
        """The largest total a workspace was found storing, and how many
        workspaces were past `NEAR_QUOTA` of the quota, as of each one's last
        post with files in this process."""
        near = NEAR_QUOTA * self.workspace_quota_bytes
        stored = [held.bytes for held in self._stored.values()]
        yield GaugeReading(MEDIA_STORED_BYTES_LARGEST, max(stored, default=0), {})
        yield GaugeReading(
            MEDIA_WORKSPACES_NEAR_QUOTA,
            sum(1 for total in stored if total >= near),
            {},
        )
