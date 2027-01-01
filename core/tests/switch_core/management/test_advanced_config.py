"""Each provider's advanced-configuration schema, and how a definition is held to it."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from switch_core.feature_flags import ADDITIONAL_AGENT_PROVIDERS, GROK_BUILD
from switch_core.management.advanced_config import validate_advanced_config
from switch_core.management.schemas import DefinitionV1
from switch_core.providers.schema import advanced_config_schema, providers_schema


def test_a_definition_refuses_a_provider_switch_does_not_run() -> None:
    with pytest.raises(ValidationError) as raised:
        DefinitionV1(provider="gemini")
    assert (
        "unknown provider 'gemini'; one of claude, codex, opencode, antigravity, cursor, "
        "deepseek-harness, pi, copilot, kiro, mistral-vibe, goose, qwen, droid, cline, junie, "
        "hermes, muse" in str(raised.value)
    )


def test_the_served_provider_list() -> None:
    providers = providers_schema({ADDITIONAL_AGENT_PROVIDERS: True})["providers"]

    assert [(provider["id"], provider["label"]) for provider in providers] == [
        ("claude", "Claude Code"),
        ("codex", "Codex"),
        ("opencode", "OpenCode"),
        ("antigravity", "Antigravity"),
        ("cursor", "Cursor CLI"),
        ("deepseek-harness", "DeepSeek Harness"),
        ("pi", "Pi"),
        ("copilot", "GitHub Copilot"),
        ("kiro", "Kiro CLI"),
        ("mistral-vibe", "Mistral Vibe"),
        ("goose", "Goose"),
        ("qwen", "Qwen Code"),
        ("droid", "Factory Droid"),
        ("cline", "Cline CLI"),
        ("junie", "Junie"),
        ("hermes", "Hermes Agent"),
        ("muse", "Muse Code"),
    ]
    by_id = {provider["id"]: provider for provider in providers}
    served = advanced_config_schema()["providers"]
    for provider_id, provider in by_id.items():
        assert provider["advanced_fields"] == served[provider_id]["fields"]
    assert by_id["cursor"]["advanced_fields"] == []
    assert by_id["kiro"]["advanced_fields"] == []
    assert by_id["droid"]["advanced_fields"] == []


def test_the_served_provider_list_names_cursor_grok_build_with_its_flag_on() -> None:
    def labels(flags: dict[str, bool]) -> dict[str, str]:
        served = providers_schema({ADDITIONAL_AGENT_PROVIDERS: False, **flags})
        return {p["id"]: p["label"] for p in served["providers"]}

    assert labels({GROK_BUILD: True})["cursor"] == "Grok Build (formerly Cursor)"
    assert labels({GROK_BUILD: False})["cursor"] == "Cursor CLI"
    on, off = labels({GROK_BUILD: True}), labels({GROK_BUILD: False})
    assert {k: v for k, v in on.items() if k != "cursor"} == {
        k: v for k, v in off.items() if k != "cursor"
    }


def test_the_served_provider_list_without_the_additional_providers() -> None:
    providers = providers_schema({ADDITIONAL_AGENT_PROVIDERS: False})["providers"]

    assert [provider["id"] for provider in providers] == [
        "claude",
        "codex",
        "opencode",
        "antigravity",
        "cursor",
    ]


def test_the_served_schema() -> None:
    providers = advanced_config_schema()["providers"]

    assert set(providers) == {
        "claude",
        "codex",
        "opencode",
        "cursor",
        "antigravity",
        "deepseek-harness",
        "pi",
        "copilot",
        "kiro",
        "mistral-vibe",
        "goose",
        "qwen",
        "droid",
        "cline",
        "junie",
        "hermes",
        "muse",
    }
    assert [field["key"] for field in providers["claude"]["fields"]] == [
        "tools",
        "disallowedTools",
        "permissionMode",
        "color",
        "maxTurns",
        "background",
        "isolation",
        "effort",
        "memory",
        "compactAtTokens",
    ]
    assert [field["key"] for field in providers["opencode"]["fields"]] == [
        "variant",
        "temperature",
        "topP",
        "maxSteps",
        "webSearch",
        "smallModel",
        "compactAtTokens",
    ]
    assert [field["key"] for field in providers["codex"]["fields"]][-1] == (
        "compactAtTokens"
    )
    assert [field["key"] for field in providers["pi"]["fields"]] == ["compactAtTokens"]
    assert providers["cursor"] == {"fields": []}
    assert providers["deepseek-harness"] == {"fields": []}
    assert [field["key"] for field in providers["antigravity"]["fields"]] == [
        "effort",
        "sandbox",
    ]
    assert providers["copilot"] == {"fields": []}
    assert providers["kiro"] == {"fields": []}
    assert providers["goose"] == {"fields": []}
    assert providers["qwen"] == {"fields": []}
    assert providers["droid"] == {"fields": []}
    assert providers["junie"] == {"fields": []}
    assert providers["hermes"] == {"fields": []}
    claude = {field["key"]: field for field in providers["claude"]["fields"]}
    assert claude["isolation"] == {
        "key": "isolation",
        "label": "Isolation",
        "type": "select",
        "help": None,
        "placeholder": None,
        "options": [
            {"value": "", "label": "None"},
            {"value": "worktree", "label": "worktree (isolated git copy)"},
        ],
        "catalogue": None,
    }
    assert claude["maxTurns"]["options"] is None
    opencode = {field["key"]: field for field in providers["opencode"]["fields"]}
    assert opencode["variant"]["catalogue"] == {
        "kind": "model-variant",
        "model_field": "model",
    }
    assert opencode["smallModel"]["catalogue"] == {"kind": "model"}


@pytest.mark.parametrize(
    ("provider", "config"),
    [
        ("claude", {}),
        (
            "claude",
            {
                "tools": ["Read", "Grep"],
                "disallowedTools": ["Write"],
                "permissionMode": "plan",
                "color": "cyan",
                "maxTurns": 20,
                "background": False,
                "isolation": "worktree",
                "effort": "xhigh",
                "memory": "project",
                "compactAtTokens": 150000,
            },
        ),
        ("pi", {"compactAtTokens": 1000}),
        ("codex", {"compactAtTokens": 200000.0}),
        (
            "codex",
            {
                "effort": "none",
                "verbosity": "low",
                "reasoningSummary": "none",
                "webSearch": "false",
            },
        ),
        (
            "opencode",
            {
                "variant": "high",
                "temperature": 0.2,
                "topP": 1,
                "maxSteps": 40,
                "webSearch": "true",
                "smallModel": "ollama/gemma4:latest",
            },
        ),
        ("antigravity", {}),
        ("antigravity", {"effort": "xhigh", "sandbox": "true"}),
        ("cursor", {}),
        ("kiro", {}),
        ("droid", {}),
    ],
)
def test_valid_settings_pass(provider: str, config: dict[str, Any]) -> None:
    validate_advanced_config(provider, config)


@pytest.mark.parametrize(
    ("provider", "config", "message"),
    [
        ("claude", {"verbosity": "low"}, "claude has no setting 'verbosity'"),
        ("cursor", {"effort": "high"}, "it has no advanced configuration"),
        ("kiro", {"effort": "high"}, "it has no advanced configuration"),
        ("droid", {"effort": "high"}, "it has no advanced configuration"),
        ("claude", {"effort": "huge"}, "claude setting 'effort' must be one of"),
        ("claude", {"effort": ""}, "leave the field out to leave it unset"),
        ("claude", {"effort": None}, "leave the field out to leave it unset"),
        ("claude", {"tools": []}, "leave the field out to leave it unset"),
        ("codex", {"webSearch": True}, "codex setting 'webSearch' must be one of"),
        (
            "antigravity",
            {"effort": "max"},
            'antigravity setting \'effort\' must be one of "low", "medium", "high", "xhigh"',
        ),
        (
            "antigravity",
            {"sandbox": True},
            "antigravity setting 'sandbox' must be one of",
        ),
        (
            "antigravity",
            {"compactAtTokens": 150000},
            "antigravity has no setting 'compactAtTokens' (it takes effort, sandbox)",
        ),
        ("claude", {"maxTurns": "10"}, "claude setting 'maxTurns' must be a number"),
        ("claude", {"maxTurns": True}, "must be a number"),
        ("opencode", {"temperature": float("nan")}, "must be a finite number"),
        ("claude", {"background": "true"}, "must be true or false"),
        ("claude", {"tools": "Read"}, "must be a list of strings"),
        ("claude", {"tools": ["Read", 3]}, "must be a list of strings"),
        ("claude", {"tools": ["x"] * 65}, "at most 64 items"),
        ("claude", {"tools": ["x" * 257]}, "items must be 1 to 256 characters"),
        ("claude", {"tools": [""]}, "items must be 1 to 256 characters"),
        ("opencode", {"variant": 3}, "opencode setting 'variant' must be a string"),
        ("opencode", {"variant": "x" * 4097}, "at most 4096 characters"),
        ("claude", {f"k{n}": "v" for n in range(33)}, "at most 32 fields"),
        (
            "claude",
            {"compactAtTokens": 999},
            "claude setting 'compactAtTokens' must be a whole number of tokens, at least 1000",
        ),
        ("pi", {"compactAtTokens": 150000.5}, "must be a whole number of tokens"),
        ("codex", {"compactAtTokens": "150000"}, "must be a number"),
        ("cursor", {"compactAtTokens": 150000}, "it has no advanced configuration"),
    ],
)
def test_invalid_settings_are_refused(
    provider: str, config: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match="advanced_config") as raised:
        validate_advanced_config(provider, config)
    assert message in str(raised.value)


def test_every_problem_is_named() -> None:
    with pytest.raises(ValueError) as raised:
        validate_advanced_config("codex", {"tools": ["Read"], "effort": "low!"})
    assert "codex has no setting 'tools'" in str(raised.value)
    assert "codex setting 'effort' must be one of" in str(raised.value)


def test_a_definition_holds_its_settings_to_its_provider() -> None:
    accepted = DefinitionV1(provider="codex", advanced_config={"effort": "high"})
    with pytest.raises(ValidationError) as raised:
        DefinitionV1(provider="opencode", advanced_config={"effort": "high"})

    assert accepted.model_dump()["advanced_config"] == {"effort": "high"}
    assert DefinitionV1(provider="claude").advanced_config == {}
    assert "opencode has no setting 'effort'" in str(raised.value)


def test_a_definition_names_the_box_model_login_its_agent_uses() -> None:
    validate_advanced_config("goose", {"modelLogin": "anthropic"})
    validate_advanced_config("qwen", {"modelLogin": "openai"})

    with pytest.raises(ValueError, match="'modelLogin' must be one of"):
        validate_advanced_config("goose", {"modelLogin": "mistral"})
    with pytest.raises(ValueError, match="'modelLogin' must be one of"):
        validate_advanced_config("goose", {"modelLogin": ["anthropic"]})
    with pytest.raises(ValueError, match="kiro uses no box model login"):
        validate_advanced_config("kiro", {"modelLogin": "anthropic"})


def test_a_definition_refuses_model_options() -> None:
    with pytest.raises(ValidationError, match="model_options"):
        DefinitionV1.model_validate(
            {"provider": "claude", "model": "opus", "model_options": {"effort": "high"}}
        )
