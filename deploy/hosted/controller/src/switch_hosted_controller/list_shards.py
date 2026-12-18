"""The four add-only lists in `switch-hosted` (`box-map`, `pool-map`, `box-owners`, `box-removals`), each kept as
numbered shards: the base Secret, then `<list>-1`, `<list>-2`, … up to `<list>-15`.

A Secret holds at most 1 MiB and the cluster lets no entry go, so one Secret per list fills up for good. Each shard is
add-only too, and is sealed once its entries (keys and values, in bytes) reach its seal: the base at
`BASE_SEAL_BYTES`, which leaves today's lists as they are until they're nearly full, and each later shard at
`SHARD_SEAL_BYTES` (about 8,000 `pool-map` entries), half the limit, leaving room for the Secret's own overhead. A
seal only tells a writer where to put the next entry: readers never rely on it.

- Readers read the base, then every later shard up to the first that doesn't exist (404), whatever size each is,
  and then check the one after it: a shard that exists past a missing one fails the read (`ListGap`), and so does
  `<list>-16`, past the last this release reads, made only by a newer release with more shards. Any other error
  on any shard is raised: a list read in part is never used.
- On a cluster whose rules don't name the shards yet, `<list>-1` is refused (403): the list is its base alone, as it
  always was (`ShardedList.shards_allowed` false), and a writer keeps adding to the base past its seal, up to
  `HARD_MAX_BYTES`, as before shards. A 403 on any later shard, once `<list>-1` was read, fails the read.
- A shard that isn't `Opaque`, or carries a service account annotation, is refused whole (`ShardRefused`), and its
  data is never used: the cluster fills such a Secret with an account's token.
- An id in two shards with different values is a conflict, logged as an alert with the id and the shards it's in
  (never the values). `entries` leaves it out, so nothing is served from it; whatever deletes asks `keys_anywhere` and
  `values_anywhere`, so a conflicting id still counts as present wherever presence is what stops a delete. A writer
  never writes that id, or a value it holds, and goes on with every other.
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
#: The labels a shard made new is given: exactly the ones the cluster's policies match a list on, and nothing copied
#: from the base, so another tool's tracking labels (Argo CD's, say) never mark a shard it didn't make, and prune it.
SHARD_LABELS = {"app.kubernetes.io/managed-by": "switch-hosted"}
#: Conflicting ids named in one alert line; the count is always given.
MAX_CONFLICTS_LOGGED = 20
#: Annotations the cluster acts on in a Secret: one naming a service account has the cluster fill it with that
#: account's token, so a shard carrying one is never read.
SERVICE_ACCOUNT_ANNOTATION = "kubernetes.io/service-account"


class ListConflict(Exception):
    """A list holds an id in two shards with different values: nothing is written to it until someone fixes it."""


class ListFull(Exception):
    """A list's last shard is sealed, or a write would take a shard past `HARD_MAX_BYTES`."""


class ListGap(ValueError):
    """A shard exists past one that doesn't: the list can't be read whole."""


class ShardRefused(ValueError):
    """A shard isn't `Opaque`, or carries a service account annotation: never read, whatever it holds."""


class ListIncomplete(ValueError):
    """A list past its base's seal whose shards this account may not read (403): a shard may hold entries it can't
    see, so nothing is decided from it."""


class ShardNotReady(ValueError):
    """A mounted list can't be read whole: a shard isn't mounted, or one is empty before another that isn't."""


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
    shards_allowed: bool = (
        True  # False when the cluster refused `<list>-1` (its rules don't name shards yet)
    )

    @property
    def complete(self) -> bool:
        """Every entry the list can hold was read. Only in doubt when the cluster refused `<list>-1` and the base is
        past its seal: on today's cluster nothing made a shard, so it's the base alone, but an account refused a
        shard another may make can't be sure. What deletes on a list's word checks this."""
        return self.shards_allowed or not self.shards or not self.shards[0].sealed

    def keys_anywhere(self) -> set[str]:
        return set(self.entries) | set(self.conflicts)

    def values_anywhere(self) -> set[str]:
        values = set(self.entries.values())
        for found in self.conflicts.values():
            values |= found
        return values


def merged(base: str, shards: list[Shard], shards_allowed: bool = True) -> ShardedList:
    """The shards as one list: an id with one value across them in `entries`, an id with more in `conflicts`."""
    values: dict[str, set[str]] = {}
    held_in: dict[str, list[str]] = {}
    for shard in shards:
        for key, value in shard.entries.items():
            values.setdefault(key, set()).add(value)
            held_in.setdefault(key, []).append(shard.name)
    entries = {key: next(iter(found)) for key, found in values.items() if len(found) == 1}
    conflicts = {key: frozenset(found) for key, found in values.items() if len(found) > 1}
    if conflicts:
        # The ids and the shards holding them (ids are machine ids and namespaces), never the values.
        named = sorted(conflicts)[:MAX_CONFLICTS_LOGGED]
        logger.error(
            "List shards ALERT: %s holds %d id(s) in two shards with different values; each is treated as unknown"
            " and never written: %s",
            base,
            len(conflicts),
            "; ".join(f"{key} in {', '.join(held_in[key])}" for key in named),
        )
    return ShardedList(base, tuple(shards), entries, conflicts, shards_allowed)


def _checked(name: str, secret: Any) -> dict[str, Any]:
    """`secret` if it's a list shard to read: an `Opaque` Secret with no service account annotation. Anything else
    is refused (an alert) and none of it is used."""
    secret = secret if isinstance(secret, dict) else {}
    meta = secret.get("metadata") or {}
    annotations = meta.get("annotations") or {}
    if (
        secret.get("type", "Opaque") != "Opaque"
        or not isinstance(annotations, dict)
        or any(str(key).startswith(SERVICE_ACCOUNT_ANNOTATION) for key in annotations)
    ):
        logger.error(
            "List shards ALERT: %s isn't an Opaque list shard (type or a service account annotation); not read.",
            name,
        )
        raise ShardRefused(name)
    return secret


def _shard(
    name: str, index: int, secret: dict[str, Any], decode: Callable[[Any], dict[str, str]]
) -> Shard:
    data = secret.get("data") or {}
    if not isinstance(data, dict):
        raise ValueError(f"{name}: not keys to values")
    meta = secret.get("metadata") or {}
    return Shard(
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


def read_list(
    base: str,
    fetch: Callable[[str], Any],
    decode: Callable[[Any], dict[str, str]],
) -> ShardedList:
    """Every shard of `base`, in order, up to the first that doesn't exist, then the one after it checked
    (`ListGap` if it exists). `fetch(name)` is the Secret as the API returns it, raising `HTTPError` as the client
    does; `decode(secret)` its entries, raising whatever the reader refuses a list for. A 404 on the base is raised as
    it is (each reader knows what a missing list means to it). A 403 on `<list>-1` is a cluster whose rules don't
    name shards yet: the list is its base alone. Any other error is raised."""
    names = shard_names(base)
    shards = [_shard(base, 0, _checked(base, fetch(base)), decode)]
    allowed = True
    for index in range(1, MAX_SHARDS):
        name = names[index]
        try:
            secret = fetch(name)
        except HTTPError as error:
            if error.code == 403 and index == 1:
                allowed = False
                _shards_not_allowed(base)
                break
            if error.code == 404:
                _no_shard_after(base, index, fetch)
                break
            if error.code == 403:
                shard_refused(name, error.code)
            raise
        shards.append(_shard(name, index, _checked(name, secret), decode))
    else:
        _none_past_the_last(base, fetch)
    return merged(base, shards, allowed)


_INCOMPLETE_ALERTED: set[str] = set()


def require_complete(read: ShardedList) -> ShardedList:
    """`read` if it holds every entry the list can (`ShardedList.complete`); else `ListIncomplete`, with an alert
    once per list and process. For every reader that acts on a list's contents: past the base's seal, a list that
    isn't complete is not ready."""
    if read.complete:
        _INCOMPLETE_ALERTED.discard(read.base)
        return read
    if read.base not in _INCOMPLETE_ALERTED:
        _INCOMPLETE_ALERTED.add(read.base)
        logger.error(
            "List shards ALERT: %s is past its seal and the cluster refused reading its shards; it isn't used until"
            " it can be read whole.",
            read.base,
        )
    raise ListIncomplete(read.base)


def _no_shard_after(base: str, missing: int, fetch: Callable[[str], Any]) -> None:
    """`<base>-<missing>` doesn't exist: the shard after it mustn't either. Shards are only ever made in order, so one
    past a gap means the list can't be trusted whole (an alert, and `ListGap`)."""
    if missing + 1 >= MAX_SHARDS:
        _none_past_the_last(base, fetch)
        return
    after = shard_name(base, missing + 1)
    try:
        fetch(after)
    except HTTPError as error:
        if error.code == 404:
            return
        if error.code == 403:
            shard_refused(after, error.code)
        raise
    logger.error(
        "List shards ALERT: %s exists but %s doesn't; the list isn't read until it's put right.",
        after,
        shard_name(base, missing),
    )
    raise ListGap(after)


def _none_past_the_last(base: str, fetch: Callable[[str], Any]) -> None:
    """`<base>-<MAX_SHARDS>`, one past the last shard this release knows, mustn't exist: only a newer release with
    more shards makes it, and a list read without it isn't whole (an alert, and `ListGap`). Missing (404), or not
    readable by this account (403, a cluster whose rules name no further shard), is none."""
    past = f"{base}-{MAX_SHARDS}"
    try:
        fetch(past)
    except HTTPError as error:
        if error.code in (403, 404):
            return
        raise
    logger.error(
        "List shards ALERT: %s exists, past the last shard this release reads; the list isn't read until a release"
        " that reads it runs.",
        past,
    )
    raise ListGap(past)


_NOT_ALLOWED_LOGGED: set[str] = set()


def _shards_not_allowed(base: str) -> None:
    """Said once per list and process: on today's cluster it's every read, and nothing is wrong."""
    if base not in _NOT_ALLOWED_LOGGED:
        _NOT_ALLOWED_LOGGED.add(base)
        logger.info(
            "List %s: the cluster doesn't let this account read %s yet; the list is its base alone, as before.",
            base,
            shard_name(base, 1),
        )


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
    """A list mounted as folders: the base at `path`, each shard beside it at `<path>-1` to `<path>-15`, each read
    with `load`. Every shard is mounted as an optional Secret, so one not made yet is an empty folder. All sixteen are
    read, whatever size each is. Not ready (`ShardNotReady`, never a shorter list) if some shards are mounted and
    others aren't, or an empty one comes before one that isn't. The newest shard, just made, shows once the kubelet
    next syncs its folder, as a new entry in any Secret always has.

    A deployment from before shards mounts the base alone: the list is the base, as before, while the base is under
    its seal. Past it a shard may exist that this pod can't see, so that's not ready too, until the shards are
    mounted."""
    folders = [
        path if index == 0 else path.with_name(f"{path.name}-{index}")
        for index in range(MAX_SHARDS)
    ]
    mounted = [folder.is_dir() for folder in folders[1:]]
    shards: list[Shard] = []
    empty: str | None = None
    for index, name in enumerate(shard_names(base)):
        folder = folders[index]
        if index > 0 and not any(mounted):
            break  # a deployment from before shards: the base alone, checked below
        if index > 0 and not folder.is_dir():
            raise ShardNotReady(f"{name} is not mounted")
        files = (
            [f for f in folder.iterdir() if not f.name.startswith(".")] if folder.is_dir() else []
        )
        if index > 0 and not files:
            empty = empty or name
            continue
        if empty is not None:
            raise ShardNotReady(f"{name} has entries but {empty} doesn't")
        size = sum(len(f.name.encode()) + f.resolve().stat().st_size for f in files)
        shards.append(Shard(name, index, load(folder), size, "", {}))
    if not any(mounted) and shards[0].sealed:
        logger.error(
            "List shards ALERT: %s is past its seal and its shards aren't mounted; not read until they are.",
            base,
        )
        raise ShardNotReady(f"{base}'s shards are not mounted")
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
    `MAX_ENTRY_BYTES`; `ListConflict` if the entry's id, or its value, is in a conflict (every other id is written as
    usual); `ListFull` if there's no room. A changed entry stays in its shard, even if that takes it under its seal. On a cluster that doesn't allow shards yet (`shards_allowed` false), a new entry goes into the
    base past its seal, up to `HARD_MAX_BYTES`, as before shards."""
    if not current.shards:
        raise ValueError("the list isn't made yet")
    if any(key not in wanted for key in current.entries):
        raise ValueError("an entry would go from an add-only list")
    changes = {
        key: value
        for key, value in wanted.items()
        if current.entries.get(key) != value and key not in current.conflicts
    }
    if any(key in current.conflicts for key in wanted) and not changes:
        raise ListConflict(current.base)
    if len(changes) != 1:
        raise ValueError("a list is written one entry at a time")
    ((key, value),) = changes.items()
    if any(value in found for found in current.conflicts.values()):
        raise ListConflict(current.base)
    if entries_bytes({key: value}) > MAX_ENTRY_BYTES:
        raise ValueError("an entry is too long for a list")
    holding = [shard for shard in current.shards if key in shard.entries]
    if len(holding) > 1:
        raise ValueError("an entry held in two shards never changes")
    if holding:
        (shard,) = holding
        # A re-map may shrink its shard under its seal (a shorter namespace): readers read every shard up to the
        # first missing one, whatever its size, so a shard under its seal never hides the ones after it.
        target, entries = shard, {**shard.entries, key: value}
    else:
        newest = current.shards[-1]
        if not newest.sealed or (not current.shards_allowed and newest.index == 0):
            # Into the newest shard; or into the base past its seal, on a cluster that doesn't allow shards yet.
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
