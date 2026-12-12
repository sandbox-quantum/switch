"""Box model logins: one model provider's login given to a Switch Cloud box
once, for every provider on the box that can use that model provider.

Stored as a sealed provider login (`SealedProviderLogin`) whose "provider" is
`model:<model provider>`, for example `model:anthropic`, so it is sealed with
the same AAD scheme (the id is what the AAD names) and has the same revisions,
owner checks and removal with its controller as any provider login. The
plaintext is a `model-key` login's JSON.

Core takes one only for a model provider listed here, on a Switch Cloud box
whose controller reports `MODEL_LOGINS_FEATURE`, while the
`additional_agent_providers` flag is on.
"""

from __future__ import annotations

MODEL_LOGIN_PREFIX = "model:"

MODEL_LOGIN_CONFIG_KEY = "modelLogin"
"""The managed agent definition's advanced config key naming the box model
login the agent uses (a model provider id), where more than one fits its
provider. Not a provider field: New agent sets it beside them."""

BOX_MODEL_PROVIDERS: tuple[str, ...] = (
    "anthropic",
    "openai",
    "google",
    "vertex",
    "amazon-bedrock",
    "xai",
    "openrouter",
    "groq",
)
"""The model providers a box takes a model login for, by Switch Console's
`MODEL_PROVIDERS` ids (`google` is the Gemini API)."""


def is_model_login(login_id: str) -> bool:
    """Whether `login_id` names a box model login rather than a provider."""
    return login_id.startswith(MODEL_LOGIN_PREFIX)


def model_provider_of(login_id: str) -> str | None:
    """The model provider a box model login id names, or None for an id that
    names none a box takes."""
    if not is_model_login(login_id):
        return None
    model_provider = login_id.removeprefix(MODEL_LOGIN_PREFIX)
    return model_provider if model_provider in BOX_MODEL_PROVIDERS else None
