"""The checks the connect-Zulip form makes before anything is stored: the
organization at an address, the person's account Switch makes its bot with,
and a bot's email and key. Zulip itself is stood in for at the adapter's
classmethods, which own the calls."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.bridges.collaboration.zulip.adapter import (
    ZulipAccountCheck,
    ZulipAdapter,
    ZulipServerInfo,
    ZulipSetupCheck,
)
from switch_core.gateway.collaborations import (
    check_zulip_account,
    check_zulip_bot,
    check_zulip_server,
)
from switch_core.gateway.schemas import (
    ZulipAccountCheckRequest,
    ZulipBotCheck,
    ZulipServerCheck,
)
from switch_core.outbound import OutboundPolicy
from tests.switch_core.gateway.test_collaborations_authz import _admin

_KEY = "placeholder-api-key"
_INFO = ZulipServerInfo(
    realm_url="https://zulip.example.com",
    realm_name="Example",
    zulip_version="11.2",
    feature_level=400,
    supported=True,
)


class _Config:
    outbound_policy = object()


class _GuardedConfig:
    outbound_policy = OutboundPolicy.parse("")


class _Lifecycle:
    def __init__(self, offered: bool) -> None:
        self._offered = offered

    def adapter_class(self, bridge_type: str) -> type[ZulipAdapter] | None:
        return ZulipAdapter if self._offered and bridge_type == "zulip" else None


async def test_the_server_check_answers_the_organizations_own_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def server_info(server_url: str, *, outbound_policy: Any) -> ZulipServerInfo:
        asked.append(server_url)
        return _INFO

    monkeypatch.setattr(ZulipAdapter, "server_info", server_info)

    answer = await check_zulip_server(
        ZulipServerCheck(server_url="  https://chat.example.com/  "),
        _admin(),
        _Config(),  # type: ignore[arg-type]
        _Lifecycle(offered=True),  # type: ignore[arg-type]
    )

    assert asked == ["https://chat.example.com/"]
    assert answer.realm_url == "https://zulip.example.com"
    assert answer.supported


async def test_the_bot_check_never_returns_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given: list[dict[str, object]] = []

    async def check_setup(
        connection_config: dict[str, object], *, outbound_policy: Any
    ) -> ZulipSetupCheck:
        given.append(connection_config)
        return ZulipSetupCheck(
            server=_INFO,
            bot_full_name="Switch",
            bot_email="switch-bot@zulip.example.com",
            owner_name="Ada",
            agent_bots_owner_name=None,
            turn_mode="reactions",
        )

    monkeypatch.setattr(ZulipAdapter, "check_setup", check_setup)

    answer = await check_zulip_bot(
        ZulipBotCheck(
            server_url="https://zulip.example.com",
            bot_email=" switch-bot@zulip.example.com ",
            api_key=f" {_KEY} ",  # type: ignore[arg-type]
        ),
        _admin(),
        _Config(),  # type: ignore[arg-type]
        _Lifecycle(offered=True),  # type: ignore[arg-type]
    )

    assert given == [
        {
            "server_url": "https://zulip.example.com",
            "bot_email": "switch-bot@zulip.example.com",
            "api_key": _KEY,
            "owner_email": None,
            "owner_api_key": None,
        }
    ]
    assert answer.turn_mode == "reactions"
    assert answer.owner_name == "Ada"
    assert answer.agent_bots_owner_name is None
    assert _KEY not in answer.model_dump_json()


async def test_the_bot_check_takes_an_agent_bots_owner_and_returns_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given: list[dict[str, object]] = []
    owner_key = "placeholder-owner-key"

    async def check_setup(
        connection_config: dict[str, object], *, outbound_policy: Any
    ) -> ZulipSetupCheck:
        given.append(connection_config)
        return ZulipSetupCheck(
            server=_INFO,
            bot_full_name="Switch",
            bot_email="switch-bot@zulip.example.com",
            owner_name="Ada",
            agent_bots_owner_name="Grace",
            turn_mode="live",
        )

    monkeypatch.setattr(ZulipAdapter, "check_setup", check_setup)

    answer = await check_zulip_bot(
        ZulipBotCheck(
            server_url="https://zulip.example.com",
            bot_email="switch-bot@zulip.example.com",
            api_key=_KEY,  # type: ignore[arg-type]
            owner_email="grace@example.com",
            owner_api_key=owner_key,  # type: ignore[arg-type]
        ),
        _admin(),
        _Config(),  # type: ignore[arg-type]
        _Lifecycle(offered=True),  # type: ignore[arg-type]
    )

    assert given[0]["owner_email"] == "grace@example.com"
    assert given[0]["owner_api_key"] == owner_key
    assert answer.agent_bots_owner_name == "Grace"
    assert owner_key not in answer.model_dump_json()


async def test_a_refusal_is_its_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check_setup(
        connection_config: dict[str, object], *, outbound_policy: Any
    ) -> ZulipSetupCheck:
        raise BridgeCredentialError("Switch needs a Generic bot.")

    monkeypatch.setattr(ZulipAdapter, "check_setup", check_setup)

    with pytest.raises(HTTPException) as refused:
        await check_zulip_bot(
            ZulipBotCheck(
                server_url="https://zulip.example.com",
                bot_email="switch-bot@zulip.example.com",
                api_key=_KEY,  # type: ignore[arg-type]
            ),
            _admin(),
            _Config(),  # type: ignore[arg-type]
            _Lifecycle(offered=True),  # type: ignore[arg-type]
        )

    assert refused.value.status_code == 422
    assert refused.value.detail == "Switch needs a Generic bot."


@pytest.mark.parametrize(
    "server_url", ["https://chat..example.com", "https://xn--zz.example.com"]
)
async def test_an_address_that_is_no_host_name_is_a_sentence_not_a_crash(
    server_url: str,
) -> None:
    """A typo such as a doubled dot otherwise fails inside the name lookup,
    with an error neither check expects."""
    sentence = "The server URL's address isn't a valid host name."
    with pytest.raises(HTTPException) as refused:
        await check_zulip_server(
            ZulipServerCheck(server_url=server_url),
            _admin(),
            _GuardedConfig(),  # type: ignore[arg-type]
            _Lifecycle(offered=True),  # type: ignore[arg-type]
        )
    assert (refused.value.status_code, refused.value.detail) == (422, sentence)
    with pytest.raises(HTTPException) as refused:
        await check_zulip_bot(
            ZulipBotCheck(
                server_url=server_url,
                bot_email="switch-bot@zulip.example.com",
                api_key=_KEY,  # type: ignore[arg-type]
            ),
            _admin(),
            _GuardedConfig(),  # type: ignore[arg-type]
            _Lifecycle(offered=True),  # type: ignore[arg-type]
        )
    assert (refused.value.status_code, refused.value.detail) == (422, sentence)


async def test_a_server_that_does_not_offer_zulip_checks_nothing() -> None:
    with pytest.raises(HTTPException) as refused:
        await check_zulip_server(
            ZulipServerCheck(server_url="https://zulip.example.com"),
            _admin(),
            _Config(),  # type: ignore[arg-type]
            _Lifecycle(offered=False),  # type: ignore[arg-type]
        )

    assert refused.value.status_code == 404


async def test_the_account_check_never_returns_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given: list[tuple[str, str, str]] = []

    async def check_account(
        server_url: str, email: str, api_key: str, *, outbound_policy: Any
    ) -> ZulipAccountCheck:
        given.append((server_url, email, api_key))
        return ZulipAccountCheck(server=_INFO, full_name="Grace", turn_mode="live")

    monkeypatch.setattr(ZulipAdapter, "check_account", check_account)

    answer = await check_zulip_account(
        ZulipAccountCheckRequest(
            server_url=" https://zulip.example.com ",
            email=" grace@example.com ",
            api_key=f" {_KEY} ",  # type: ignore[arg-type]
        ),
        _admin(),
        _Config(),  # type: ignore[arg-type]
        _Lifecycle(offered=True),  # type: ignore[arg-type]
    )

    assert given == [("https://zulip.example.com", "grace@example.com", _KEY)]
    assert answer.full_name == "Grace"
    assert answer.realm_url == "https://zulip.example.com"
    assert answer.turn_mode == "live"
    assert _KEY not in answer.model_dump_json()


async def test_an_account_refusal_is_its_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check_account(
        server_url: str, email: str, api_key: str, *, outbound_policy: Any
    ) -> ZulipAccountCheck:
        raise BridgeCredentialError("This is a bot's zuliprc.")

    monkeypatch.setattr(ZulipAdapter, "check_account", check_account)

    with pytest.raises(HTTPException) as refused:
        await check_zulip_account(
            ZulipAccountCheckRequest(
                server_url="https://zulip.example.com",
                email="switch-bot@zulip.example.com",
                api_key=_KEY,  # type: ignore[arg-type]
            ),
            _admin(),
            _Config(),  # type: ignore[arg-type]
            _Lifecycle(offered=True),  # type: ignore[arg-type]
        )

    assert (refused.value.status_code, refused.value.detail) == (
        422,
        "This is a bot's zuliprc.",
    )


async def test_a_server_that_does_not_offer_zulip_checks_no_account() -> None:
    with pytest.raises(HTTPException) as refused:
        await check_zulip_account(
            ZulipAccountCheckRequest(
                server_url="https://zulip.example.com",
                email="grace@example.com",
                api_key=_KEY,  # type: ignore[arg-type]
            ),
            _admin(),
            _Config(),  # type: ignore[arg-type]
            _Lifecycle(offered=False),  # type: ignore[arg-type]
        )

    assert refused.value.status_code == 404
