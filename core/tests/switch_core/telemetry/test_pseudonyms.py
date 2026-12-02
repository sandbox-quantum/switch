"""The ids a person's events are reported under."""

from __future__ import annotations

import re
import uuid

import pytest

from switch_core.telemetry.pseudonyms import (
    DEVICE_ID_ATTRIBUTE,
    USER_ID_ATTRIBUTE,
    Pseudonyms,
)

_KEY = bytes(range(32))


def test_a_person_gets_the_same_ids_every_time() -> None:
    assert Pseudonyms(_KEY).of("user-1") == Pseudonyms(_KEY).of("user-1")


def test_people_and_deployments_get_different_ids() -> None:
    one = Pseudonyms(_KEY)
    other_deployment = Pseudonyms(bytes(reversed(range(32))))

    assert one.of("user-1").user_id != one.of("user-2").user_id
    assert one.of("user-1").user_id != other_deployment.of("user-1").user_id
    assert one.of("user-1").device_id != other_deployment.of("user-1").device_id


def test_neither_id_carries_the_account() -> None:
    account = "3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83"
    ids = Pseudonyms(_KEY).of(account)

    assert account not in ids.user_id
    assert account.replace("-", "") not in ids.user_id
    assert ids.device_id != account


def test_the_ids_are_what_the_relay_accepts() -> None:
    """A user id under five characters fails the whole event at Amplitude, and
    a record's device id must be a canonical, non-nil UUID."""
    ids = Pseudonyms(_KEY).of("user-1")

    assert re.fullmatch(r"[0-9a-f]{32}", ids.user_id)
    device = uuid.UUID(ids.device_id)
    assert str(device) == ids.device_id
    assert device.version == 4
    assert device != uuid.UUID(int=0)


def test_the_attributes_name_both() -> None:
    ids = Pseudonyms(_KEY).of("user-1")

    assert Pseudonyms(_KEY).attributes("user-1") == {
        USER_ID_ATTRIBUTE: ids.user_id,
        DEVICE_ID_ATTRIBUTE: ids.device_id,
    }


def test_a_short_key_is_refused() -> None:
    with pytest.raises(ValueError, match="shorter than 16 bytes"):
        Pseudonyms(b"short")
