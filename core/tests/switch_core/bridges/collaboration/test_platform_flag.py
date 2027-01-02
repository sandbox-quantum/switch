from unittest.mock import MagicMock

from switch_core.bridges.collaboration.platforms import PLATFORMS, register_platforms
from switch_core.feature_flags import ADDITIONAL_MESSAGING_PLATFORMS, ZULIP_MESSAGING

_ESTABLISHED = {"mattermost", "slack", "teams", "discord", "telegram"}


def _registered(flags: dict[str, bool]) -> set[str]:
    lifecycle = MagicMock()
    register_platforms(lifecycle, flags)
    return {call.args[0] for call in lifecycle.register_adapter.call_args_list}


def test_additional_platforms_are_not_registered_with_the_flag_off() -> None:
    assert (
        _registered({ADDITIONAL_MESSAGING_PLATFORMS: False, ZULIP_MESSAGING: False})
        == _ESTABLISHED
    )


def test_every_platform_is_registered_with_the_flag_on() -> None:
    assert _registered(
        {ADDITIONAL_MESSAGING_PLATFORMS: True, ZULIP_MESSAGING: False}
    ) == {p.key for p in PLATFORMS}


def test_zulip_alone_is_registered_with_its_own_flag() -> None:
    assert _registered(
        {ADDITIONAL_MESSAGING_PLATFORMS: False, ZULIP_MESSAGING: True}
    ) == _ESTABLISHED | {"zulip"}


def test_a_platform_left_out_is_noted_with_the_flags_that_offer_it() -> None:
    lifecycle = MagicMock()
    register_platforms(
        lifecycle, {ADDITIONAL_MESSAGING_PLATFORMS: False, ZULIP_MESSAGING: False}
    )

    unoffered = {
        call.args[0]: (call.args[1], call.args[2])
        for call in lifecycle.register_unoffered.call_args_list
    }
    assert set(unoffered) == {p.key for p in PLATFORMS} - _ESTABLISHED
    assert unoffered["zulip"] == (
        "Zulip",
        frozenset({ZULIP_MESSAGING, ADDITIONAL_MESSAGING_PLATFORMS}),
    )
