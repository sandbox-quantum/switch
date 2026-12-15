"""The four add-only lists in `switch-hosted` (`box-map`, `pool-map`, `box-owners`, `box-removals`), each kept as
numbered shards: the base Secret, then `<list>-1`, `<list>-2`, … up to `<list>-15`.

A Secret holds at most 1 MiB and the cluster lets no entry go, so one Secret per list fills up for good. Each shard is
add-only too, and is sealed once its entries (keys and values, in bytes) reach its seal: the base at
`BASE_SEAL_BYTES`, which leaves today's lists as they are until they're nearly full, and each later shard at
`SHARD_SEAL_BYTES` (about 8,000 `pool-map` entries), half the limit, leaving room for the Secret's own overhead.

- Readers read the base, then the next shard only while the one before is sealed, and stop at the first that doesn't
  exist (404). A list whose base isn't sealed is read with exactly the one call it always was. Any other error on any
  shard is raised: a list read in part is never used.
- An id in two shards with different values is a conflict, logged as an alert. `entries` leaves it out, so nothing is
  served from it; whatever deletes asks `keys_anywhere` and `values_anywhere`, so a conflicting id still counts as
  present wherever presence is what stops a delete.
- Writers change one entry at a time (`plan_write`): a new entry goes into the newest shard, or into the next shard,
  made new, once the newest is sealed; a changed entry (a box-map re-map) is written in the shard that holds it.
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

logger = logging.getLogger(__name__)

LISTS = ("box-map", "pool-map", "box-owners", "box-removals")
#: Shards per list, the base included: `<list>-1` to `<list>-15` after it. RBAC can't grant a name by pattern, so
#: the deployment lists each of these names; past the last, nothing more is ever written.
MAX_SHARDS = 16
#: The base Secret's seal: today's lists keep filling exactly as before until here (about 13,900 pool-map entries).
BASE_SEAL_BYTES = 896 * 1024
#: Every later shard's seal: about 8,000 pool-map entries (66 bytes each), half of the Secret's limit.
SHARD_SEAL_BYTES = 512 * 1024
#: No shard is ever written past this, whatever its seal: margin under the 1 MiB limit for the Secret's overhead.
HARD_MAX_BYTES = 960 * 1024
#: The longest entry ever written (key and value, in bytes). Real entries are under 100.
MAX_ENTRY_BYTES = 512


class ListConflict(Exception):
    """A list holds an id in two shards with different values: nothing is written to it until someone fixes it."""


class ListFull(Exception):
    """A list's last shard is sealed, or a write would take a shard past `HARD_MAX_BYTES`."""


def shard_name(base: str, index: int) -> str:
    if base not in LISTS:
        raise ValueError("not one of the lists")
    if not 0 <= index < MAX_SHARDS:
        raise ValueError("not a shard of a list")
    return base if index == 0 else f"{base}-{index}"


def shard_names(base: str) -> tuple[str, ...]:
    return tuple(shard_name(base, index) for index in range(MAX_SHARDS))


def is_shard_name(name: str) -> bool:
    """Any list's base or numbered shard, exactly as `shard_name` writes it."""
    return any(name in shard_names(base) for base in LISTS)


def seal_bytes(index: int) -> int:
    return BASE_SEAL_BYTES if index == 0 else SHARD_SEAL_BYTES


def entries_bytes(entries: Mapping[str, str]) -> int:
    """A shard's size as its seal counts it: every key and value, in UTF-8 bytes."""
    return sum(len(key.encode()) + len(value.encode()) for key, value in entries.items())


def _data_bytes(data: Mapping[str, Any]) -> int:
    """`entries_bytes` of a Secret's `data` as the API returns it (each value base64), counted without decoding, so
    the seal is the same whatever a reader goes on to skip or refuse."""
    total = 0
    for key, value in data.items():
        text = str(value)
        total += len(str(key).encode()) + len(text) * 3 // 4 - text[-2:].count("=")
    return total


@dataclass(frozen=True)
class Shard:
    name: str
    index: int
    entries: dict[str, str]
    size: int
    version: str  # the Secret's resourceVersion, "" for a mounted shard
    meta: dict[str, dict[str, str]]  # its labels and annotations, which a write keeps as they are

    @property
    def sealed(self) -> bool:
        return self.size >= seal_bytes(self.index)


@dataclass(frozen=True)
class ShardedList:
    base: str
    shards: tuple[Shard, ...]
    entries: dict[str, str]  # every id with one value across the shards
    conflicts: dict[str, frozenset[str]]  # every id with more than one, and its values

    def keys_anywhere(self) -> set[str]:
        return set(self.entries) | set(self.conflicts)

    def values_anywhere(self) -> set[str]:
        values = set(self.entries.values())
        for found in self.conflicts.values():
            values |= found
        return values


def merged(base: str, shards: list[Shard]) -> ShardedList:
    """The shards as one list: an id with one value across them in `entries`, an id with more in `conflicts`."""
    values: dict[str, set[str]] = {}
    for shard in shards:
        for key, value in shard.entries.items():
            values.setdefault(key, set()).add(value)
    entries = {key: next(iter(found)) for key, found in values.items() if len(found) == 1}
    conflicts = {key: frozenset(found) for key, found in values.items() if len(found) > 1}
    if conflicts:
        logger.error(
            "List shards ALERT: %s holds %d id(s) in two shards with different values; treated as unknown.",
            base,
            len(conflicts),
        )
    return ShardedList(base, tuple(shards), entries, conflicts)


def read_list(
    base: str,
    fetch: Callable[[str], Any],
    decode: Callable[[Any], dict[str, str]],
) -> ShardedList:
    """Every shard of `base`, in order. `fetch(name)` is the Secret as the API returns it, raising `HTTPError` as the
    client does; `decode(secret)` its entries, raising whatever the reader refuses a list for. A 404 on the base is
    raised as it is (each reader knows what a missing list means to it); on a later shard it ends the list."""
    shards: list[Shard] = []
    for index, name in enumerate(shard_names(base)):
        try:
            secret = fetch(name)
        except HTTPError as error:
            if index > 0 and error.code == 404:
                break
            if index > 0 and error.code == 403:
                shard_refused(name, error.code)
            raise
        secret = secret if isinstance(secret, dict) else {}
        data = secret.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError(f"{name}: not keys to values")
        meta = secret.get("metadata") or {}
        shard = Shard(
            name=name,
            index=index,
            entries=decode(secret),
            size=_data_bytes(data),
            version=str(meta.get("resourceVersion") or ""),
            meta={
                key: dict(meta[key])
                for key in ("labels", "annotations")
                if isinstance(meta.get(key), dict)
            },
        )
        shards.append(shard)
        if not shard.sealed:
            break
    return merged(base, shards)


def shard_refused(name: str, status: int) -> None:
    """The alert for a shard the cluster won't let this account read or make: its RBAC or admission policies don't
    name the list's shards yet. Nothing is lost (the base and every earlier shard stay as they are), but nothing more
    is done on the list until they do."""
    logger.error(
        "List shards ALERT: the cluster refused %s (%d): its rules don't allow this list's shards yet; nothing more"
        " is done on the list until they do.",
        name,
        status,
    )


def read_mounted(base: str, path: Path, load: Callable[[Path], dict[str, str]]) -> ShardedList:
    """A list mounted as folders: the base at `path`, each shard beside it at `<path>-1`, `<path>-2`, …, each read
    with `load`. Each shard is mounted as an optional Secret, so one not made yet is an empty folder, which ends the
    list as a 404 does for the API's readers. A shard the reader needs that isn't mounted at all raises
    (`FileNotFoundError`): the deployment hasn't mounted it, and the list can't be read whole."""
    shards: list[Shard] = []
    for index, name in enumerate(shard_names(base)):
        folder = path if index == 0 else path.with_name(f"{path.name}-{index}")
        if index > 0 and not folder.is_dir():
            raise FileNotFoundError(f"{name} is not mounted")
        files = (
            [f for f in folder.iterdir() if not f.name.startswith(".")] if folder.is_dir() else []
        )
        if index > 0 and not files:
            break
        size = sum(len(f.name.encode()) + f.resolve().stat().st_size for f in files)
        shard = Shard(name, index, load(folder), size, "", {})
        shards.append(shard)
        if not shard.sealed:
            break
    return merged(base, shards)


def decode_lenient(secret: Any) -> dict[str, str]:
    """Each value base64-decoded as the operator, reaper and remover always have: an entry that won't decode raises."""
    data = (secret.get("data") if isinstance(secret, dict) else None) or {}
    try:
        return {str(key): base64.b64decode(value).decode() for key, value in data.items()}
    except (binascii.Error, UnicodeDecodeError):
        raise ValueError("a list value is not base64 text") from None


@dataclass(frozen=True)
class ShardWrite:
    """One write a change to a list comes to: the shard's whole new content, and the shard it replaces (its version
    and labels), or None when the shard is made new."""

    name: str
    index: int
    entries: dict[str, str]
    replaces: Shard | None


def plan_write(current: ShardedList, wanted: Mapping[str, str]) -> ShardWrite:
    """Where `wanted` (the list as the caller read it, with exactly one entry added or changed) is written.

    Refused (ValueError) if an entry would go, more or less than one would change, or the entry is over
    `MAX_ENTRY_BYTES`; `ListConflict` if the list holds a conflict; `ListFull` if there's no room. A changed entry
    stays in its shard, and a sealed shard is never taken back under its seal, so readers never stop short of a
    shard that holds entries."""
    if not current.shards:
        raise ValueError("the list isn't made yet")
    if current.conflicts:
        raise ListConflict(current.base)
    if any(key not in wanted for key in current.entries):
        raise ValueError("an entry would go from an add-only list")
    changes = {key: value for key, value in wanted.items() if current.entries.get(key) != value}
    if len(changes) != 1:
        raise ValueError("a list is written one entry at a time")
    ((key, value),) = changes.items()
    if entries_bytes({key: value}) > MAX_ENTRY_BYTES:
        raise ValueError("an entry is too long for a list")
    holding = [shard for shard in current.shards if key in shard.entries]
    if len(holding) > 1:
        raise ValueError("an entry held in two shards never changes")
    if holding:
        (shard,) = holding
        target, entries = shard, {**shard.entries, key: value}
        if shard.sealed and entries_bytes(entries) < seal_bytes(shard.index):
            raise ValueError("a change would take a sealed shard back under its seal")
    else:
        newest = current.shards[-1]
        if not newest.sealed:
            target, entries = newest, {**newest.entries, key: value}
        elif newest.index + 1 < MAX_SHARDS:
            index = newest.index + 1
            entries = {key: value}
            _check_room(entries)
            return ShardWrite(shard_name(current.base, index), index, entries, None)
        else:
            logger.error(
                "List shards ALERT: %s is full: its last shard is sealed; nothing more can be added.",
                current.base,
            )
            raise ListFull(current.base)
    _check_room(entries)
    return ShardWrite(target.name, target.index, entries, target)


def _check_room(entries: Mapping[str, str]) -> None:
    if entries_bytes(entries) > HARD_MAX_BYTES:
        logger.error("List shards ALERT: a shard would pass its hard limit; not written.")
        raise ListFull()
