"""The ids a person's events are reported under."""

from __future__ import annotations

import re
import uuid

import pytest

from switch_core.telemetry.attribution import chat_account_key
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

    assert Pseudonyms(_KEY).attributes("user-1", None, None) == {
        USER_ID_ATTRIBUTE: ids.user_id,
        DEVICE_ID_ATTRIBUTE: ids.device_id,
    }


def test_a_chat_account_is_a_device_of_its_own() -> None:
    """Stable, a UUID the relay accepts, and unrelated to any account's ids,
    the platform's id for it, or the same account on another deployment."""
    pseudonyms = Pseudonyms(_KEY)
    chat = chat_account_key("bridge-1", "U024BE7LH")
    device = pseudonyms.chat_device_id(chat)

    assert device == Pseudonyms(_KEY).chat_device_id(chat)
    assert uuid.UUID(device).version == 4
    assert str(uuid.UUID(device)) == device
    assert "U024BE7LH" not in device
    assert device != pseudonyms.of(chat).device_id
    assert device != pseudonyms.chat_device_id(
        chat_account_key("bridge-2", "U024BE7LH")
    )
    assert device != Pseudonyms(bytes(reversed(range(32)))).chat_device_id(chat)


def test_a_chat_account_with_no_switch_account_has_only_its_device() -> None:
    """An anonymous person to Amplitude: no user id."""
    chat = chat_account_key("bridge-1", "U024BE7LH")

    assert Pseudonyms(_KEY).attributes(None, chat, None) == {
        DEVICE_ID_ATTRIBUTE: Pseudonyms(_KEY).chat_device_id(chat)
    }


def test_a_linked_chat_account_carries_the_account_and_its_device() -> None:
    """Seen together once, Amplitude merges what the chat account did before
    the link into the person's account."""
    chat = chat_account_key("bridge-1", "U024BE7LH")
    pseudonyms = Pseudonyms(_KEY)

    assert pseudonyms.attributes("user-1", chat, None) == {
        USER_ID_ATTRIBUTE: pseudonyms.of("user-1").user_id,
        DEVICE_ID_ATTRIBUTE: pseudonyms.chat_device_id(chat),
    }


def test_a_browser_with_no_chat_account_is_its_own_device() -> None:
    """A dashboard visitor with neither an account nor a chat account: still
    one person across the visit, by the browser's id alone."""
    pseudonyms = Pseudonyms(_KEY)

    assert pseudonyms.attributes(None, None, "browser-1") == {
        DEVICE_ID_ATTRIBUTE: pseudonyms.browser_device_id("browser-1")
    }


def test_a_chat_account_wins_over_a_browser() -> None:
    """Both are only ever known apart: a messaging-app sender is never also a
    dashboard visitor in the same event, but if both were passed, the chat
    account is the device that matters."""
    pseudonyms = Pseudonyms(_KEY)
    chat = chat_account_key("bridge-1", "U024BE7LH")

    assert pseudonyms.attributes(None, chat, "browser-1") == {
        DEVICE_ID_ATTRIBUTE: pseudonyms.chat_device_id(chat)
    }


def test_neither_is_no_one() -> None:
    assert Pseudonyms(_KEY).attributes(None, None, None) == {}


def test_a_short_key_is_refused() -> None:
    with pytest.raises(ValueError, match="shorter than 16 bytes"):
        Pseudonyms(b"short")
