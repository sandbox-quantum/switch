"""Half-configuring the shared Google Chat app has to be a startup error.

The five values are useless apart: without the OAuth client an organisation's
admin has nothing to sign in through, without the service account the app
signs in to nothing, and without the project and subscription there are no
events to pull. A deployment that sets some of them looks configured, offers
the button, and breaks, so it does not start. And an app with no public
origin builds its sign-in redirect against nothing, which Google refuses.
"""

import json

import pytest

from switch_core.config import SwitchConfig

_BASE_KWARGS = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_password="pw",
    db_name="switch",
    id_server_name="switch.local",
    agent_registration_token="token",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    gateway_admin_email="admin@example.com",
    gateway_admin_password="pw",
)

_KEY = json.dumps(
    {
        "type": "service_account",
        "client_email": "switch-chat@switch-ai.iam.gserviceaccount.com",
        "private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n",
    }
)

_APP = dict(
    google_chat_app_client_id="client-id.apps.googleusercontent.com",
    google_chat_app_client_secret="secret",
    google_chat_app_service_account_json=_KEY,
    google_chat_app_project_id="switch-ai",
    google_chat_app_subscription_id="switch-chat-sub",
)
_ORIGIN = "https://switch.example"


def _config(**overrides: object) -> SwitchConfig:
    return SwitchConfig(**{**_BASE_KWARGS, **overrides})  # type: ignore[arg-type]


def test_setting_none_of_them_is_the_ordinary_case() -> None:
    assert _config().google_chat_app_client_id is None


def test_setting_all_five_with_a_public_origin_is_accepted() -> None:
    config = _config(**_APP, messaging_public_url=_ORIGIN)
    assert config.google_chat_app_subscription_id == "switch-chat-sub"
    assert config.google_chat_app_topic_id is None


def test_the_topic_is_optional_and_only_with_the_app() -> None:
    config = _config(
        **_APP, google_chat_app_topic_id="switch-chat", messaging_public_url=_ORIGIN
    )
    assert config.google_chat_app_topic_id == "switch-chat"
    with pytest.raises(ValueError, match="GOOGLE_CHAT_APP_TOPIC_ID is set"):
        _config(google_chat_app_topic_id="switch-chat")


@pytest.mark.parametrize("missing", sorted(_APP))
def test_setting_some_of_them_raises(missing: str) -> None:
    partial = {key: value for key, value in _APP.items() if key != missing}
    with pytest.raises(ValueError, match="Partial shared Google Chat app config"):
        _config(**partial, messaging_public_url=_ORIGIN)


@pytest.mark.parametrize(
    "key",
    [
        "not json",
        json.dumps(["a", "list"]),
        json.dumps(
            {"type": "authorized_user", "client_email": "a", "private_key": "b"}
        ),
        json.dumps({"type": "service_account", "client_email": "a"}),
    ],
)
def test_a_key_that_is_not_a_service_account_key_raises(key: str) -> None:
    app = {**_APP, "google_chat_app_service_account_json": key}
    with pytest.raises(ValueError, match="GOOGLE_CHAT_APP_SERVICE_ACCOUNT_JSON"):
        _config(**app, messaging_public_url=_ORIGIN)


def test_an_app_with_no_public_origin_raises() -> None:
    """The sign-in redirect is built from it, and Google compares it exactly."""
    with pytest.raises(ValueError, match="MESSAGING_PUBLIC_URL"):
        _config(**_APP)
