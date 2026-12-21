from unittest.mock import MagicMock

from switch_core.bridges.collaboration.platforms import PLATFORMS, register_platforms
from switch_core.feature_flags import (
    ADDITIONAL_MESSAGING_PLATFORMS,
    SIGNAL_MESSAGING,
    ZULIP_MESSAGING,
)

_ESTABLISHED = {"mattermost", "slack", "teams", "discord", "telegram"}
_ALL_OFF = {
    ADDITIONAL_MESSAGING_PLATFORMS: False,
    ZULIP_MESSAGING: False,
    SIGNAL_MESSAGING: False,
}


def _registered(flags: dict[str, bool]) -> set[str]:
    lifecycle = MagicMock()
    register_platforms(lifecycle, flags)
    return {call.args[0] for call in lifecycle.register_adapter.call_args_list}


def test_additional_platforms_are_not_registered_with_the_flags_off() -> None:
    assert _registered(_ALL_OFF) == _ESTABLISHED


def test_every_platform_is_registered_with_the_additional_and_signal_flags_on() -> None:
    assert _registered(
        {**_ALL_OFF, ADDITIONAL_MESSAGING_PLATFORMS: True, SIGNAL_MESSAGING: True}
    ) == {p.key for p in PLATFORMS}


def test_zulip_alone_is_registered_with_its_own_flag() -> None:
    assert _registered({**_ALL_OFF, ZULIP_MESSAGING: True}) == _ESTABLISHED | {"zulip"}


def test_signal_follows_its_own_flag_only() -> None:
    assert _registered({**_ALL_OFF, SIGNAL_MESSAGING: True}) == _ESTABLISHED | {
        "signal"
    }
    assert "signal" not in _registered(
        {**_ALL_OFF, ADDITIONAL_MESSAGING_PLATFORMS: True, ZULIP_MESSAGING: True}
    )


def test_a_platform_left_out_is_noted_with_the_flags_that_offer_it() -> None:
    lifecycle = MagicMock()
    register_platforms(lifecycle, _ALL_OFF)

    unoffered = {
        call.args[0]: (call.args[1], call.args[2])
        for call in lifecycle.register_unoffered.call_args_list
    }
    assert set(unoffered) == {p.key for p in PLATFORMS} - _ESTABLISHED
    assert unoffered["zulip"] == (
        "Zulip",
        frozenset({ZULIP_MESSAGING, ADDITIONAL_MESSAGING_PLATFORMS}),
    )
    assert unoffered["signal"] == ("Signal", frozenset({SIGNAL_MESSAGING}))
