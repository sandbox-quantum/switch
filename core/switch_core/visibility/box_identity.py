"""A box's keyed id: the one place Core derives it.

A box is named by its keyed id, and its namespace is exactly
`agents-box-<keyed id>` (`box_provision.box_namespace_for`), so the box
operator, the egress lists and the remover keep one rule. A machine's first
box (generation 0, every box until a migration retry) is keyed by the machine
id. A move rolled back past its flip retires that box's name; an operator's
retry gives the machine's next box generation N, keyed by
`<machine id>:migration-attempt:N`, so the new box has a name of its own
while the machine row stays the same.

A warm pool box, before and after it's bound, is keyed by its own id, which
becomes the machine id at the bind: generation 0.

Nothing else in Core calls `keyed_id(KeyedIdKind.BOX, …)`
(`test_box_identity` checks the source). A reverse lookup (a keyed id back to
its machine) compares against the machine's current generation only, so a
retired box's id resolves to nothing.
"""

from __future__ import annotations

from typing import Protocol

from switch_core.visibility.keyed_id import KeyedIdKey, KeyedIdKind


class _Machine(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def box_generation(self) -> int: ...


def box_raw_id(machine_id: str, generation: int) -> str:
    """What a machine's box of `generation` is keyed from."""
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 0
    ):
        raise ValueError("a box generation is a whole number from 0")
    if generation == 0:
        return machine_id
    return f"{machine_id}:migration-attempt:{generation}"


#: Keyed ids worked out already, by key (the object), machine id and
#: generation: the box update checks name every box every few seconds during
#: a critical update. Cleared whole past `_KEYED_CACHE_MAX`.
_keyed: dict[tuple[KeyedIdKey, str, int], str] = {}
_KEYED_CACHE_MAX = 200_000


def box_keyed_id_at(key: KeyedIdKey, machine_id: str, generation: int) -> str:
    found = _keyed.get((key, machine_id, generation))
    if found is None:
        found = key.keyed_id(KeyedIdKind.BOX, box_raw_id(machine_id, generation))
        if len(_keyed) >= _KEYED_CACHE_MAX:
            _keyed.clear()
        _keyed[(key, machine_id, generation)] = found
    return found


def box_keyed_id(key: KeyedIdKey, machine: _Machine) -> str:
    """The keyed id of the machine's current box."""
    return box_keyed_id_at(key, machine.id, machine.box_generation)


def pool_box_keyed_id(key: KeyedIdKey, box_id: str) -> str:
    """A warm pool box's keyed id: its own id, generation 0."""
    return box_keyed_id_at(key, box_id, 0)
