"""A box's keyed id comes from one place (`visibility/box_identity`), so a
retried move's box, keyed by its generation, is named the same way everywhere."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import switch_core
from switch_core.visibility.box_identity import (
    box_keyed_id,
    box_keyed_id_at,
    box_raw_id,
    pool_box_keyed_id,
)
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.keyed_id import KeyedIdKey, KeyedIdKind

PACKAGE = Path(switch_core.__file__).parent
# The helper itself, and the module that defines the kinds.
ALLOWED = {
    PACKAGE / "visibility" / "box_identity.py",
    PACKAGE / "visibility" / "keyed_id.py",
}
KEY = KeyedIdKey(b"k" * 32, "k1")


class _Machine:
    def __init__(self, machine_id: str, generation: int) -> None:
        self.id = machine_id
        self.box_generation = generation


def test_nothing_outside_the_helper_derives_a_box_keyed_id() -> None:
    """Any `KeyedIdKind.BOX` outside the helper is a box keyed id derived on
    its own, which would name a retried move's box wrongly."""
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path in ALLOWED:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "BOX"
                and isinstance(node.value, ast.Name)
                and node.value.id == "KeyedIdKind"
            ):
                found.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    assert found == []


def test_a_first_box_is_keyed_by_its_machine_as_before() -> None:
    assert box_keyed_id(KEY, _Machine("m-1", 0)) == KEY.keyed_id(KeyedIdKind.BOX, "m-1")
    assert pool_box_keyed_id(KEY, "p-1") == KEY.keyed_id(KeyedIdKind.BOX, "p-1")


def test_each_generation_has_its_own_name_in_the_one_pattern() -> None:
    names = {box_keyed_id(KEY, _Machine("m-1", g)) for g in (0, 1, 2)}
    assert len(names) == 3
    for generation in (1, 2):
        keyed = box_keyed_id_at(KEY, "m-1", generation)
        assert keyed == KEY.keyed_id(
            KeyedIdKind.BOX, f"m-1:migration-attempt:{generation}"
        )
        namespace = box_namespace_for(keyed)
        assert namespace.startswith("agents-box-k1-")
        assert len(namespace) == len("agents-box-k1-") + 16


@pytest.mark.parametrize("bad", [-1, True, "1", 1.0])
def test_a_generation_is_a_whole_number_from_0(bad) -> None:
    with pytest.raises(ValueError):
        box_raw_id("m-1", bad)


def test_keyed_ids_are_worked_out_once_per_key_and_box() -> None:
    """Asked every few seconds for every box during a critical update: kept,
    per key object, so another key never gets this one's answer."""
    from switch_core.visibility import box_identity
    from switch_core.visibility.box_identity import box_keyed_id_at
    from switch_core.visibility.keyed_id import KeyedIdKey

    other = KeyedIdKey(b"o" * 32, "k2")
    first = box_keyed_id_at(KEY, "m-cache", 3)
    assert box_keyed_id_at(KEY, "m-cache", 3) == first
    assert (KEY, "m-cache", 3) in box_identity._keyed
    assert box_keyed_id_at(other, "m-cache", 3) == other.keyed_id(
        KeyedIdKind.BOX, "m-cache:migration-attempt:3"
    )
    assert box_keyed_id_at(other, "m-cache", 3) != first
