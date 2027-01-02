"""Which digest each room skill delivers as, kept in this process.

A skill's piece digest is of its files as rendered for the agent's owner, so
it can't be known without reading and rendering them. The assignment does
that for every room skill an agent is sent; this cache keeps the result, so
a download can find the requested digest among the skills the agent is sent
and read only that one (`skills_service.room_skill_piece`).

It maps only what a digest depends on to the digest, never a skill to an
agent: which skills an agent may download is decided afresh on every
request, from metadata, and an entry for a skill the agent isn't sent is
never looked at. Bounded, least recently used first out; per process, so
each process fills its own after a restart, and its first download for an
agent it hasn't served an assignment to reads every skill sent, as before.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

# Bump when what a skill renders to on its way to a device changes
# (`render_skill_markdown`, `frontmatter_for_others`, `skill_pieces`), so an
# entry from before can't be taken for the new digest. A download also checks
# the digest of the piece it builds, so a missed bump costs a fallback, not a
# wrong piece.
RENDER_VERSION = 1

# About 200 bytes an entry; one per (skill revision, form) sent to any agent.
DEFAULT_MAX_ENTRIES = 20_000

Form = Literal["author", "others"]


@dataclass(frozen=True, slots=True)
class PieceDigestKey:
    """What a room skill's digest depends on: the skill, its content (name,
    title, description and each file's path and hash), whether its receiver's
    owner wrote it (`author`) or gets its header cut down (`others`), and the
    renderer."""

    skill_id: str
    content: str
    form: Form
    render_version: int


def content_key(
    slug: str, title: str, description: str, files: Iterable[tuple[str, str]]
) -> str:
    """A hash of everything in a skill a piece is rendered from, read from its
    row and its files' manifest, without the files themselves."""
    h = hashlib.sha256()
    for part in (slug, title, description):
        h.update(part.encode())
        h.update(b"\0")
    for path, sha in sorted(files):
        h.update(f"{path}\0{sha}\0".encode())
    return h.hexdigest()


class PieceDigestCache:
    """A bounded map from `PieceDigestKey` to digest; 0 entries keeps none."""

    def __init__(self, max_entries: int) -> None:
        self.max_entries = max(0, max_entries)
        self._entries: OrderedDict[PieceDigestKey, str] = OrderedDict()
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: PieceDigestKey) -> str | None:
        with self._lock:
            digest = self._entries.get(key)
            if digest is not None:
                self._entries.move_to_end(key)
            return digest

    def put(self, key: PieceDigestKey, digest: str) -> None:
        if self.max_entries == 0:
            return
        with self._lock:
            self._entries[key] = digest
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)


_cache = PieceDigestCache(DEFAULT_MAX_ENTRIES)


def cache() -> PieceDigestCache:
    return _cache


def configure(max_entries: int) -> None:
    """A fresh cache of `max_entries` (SKILL_PIECE_DIGEST_CACHE_ENTRIES)."""
    global _cache
    _cache = PieceDigestCache(max_entries)


def key(skill_id: str, content: str, form: Form) -> PieceDigestKey:
    return PieceDigestKey(skill_id, content, form, RENDER_VERSION)
