"""What Switch can do for each provider beyond running it, held equal to
Switch Console's runtime registry and to the hosted egress lists."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, get_args

import pytest

from switch_core.feature_flags import ADDITIONAL_AGENT_PROVIDERS
from switch_core.providers.registry import (
    ModelProvider,
    agent_provider,
    agent_providers,
    browser_sign_in_offered,
    kept_on_box,
    provider_ids,
)
from switch_core.providers.schema import (
    auto_mode_wire,
    capabilities_wire,
    providers_schema,
)

_REPO = Path(__file__).resolve().parents[4]

# Both registries' values, in the shape core serves them (capabilities and
# auto mode), with the box's sign-in proxy host. Switch Console's
# `support.test.ts` holds its runtime registry to the same file.
_SUPPORT = _REPO / "console/packages/agent-providers/src/providers/support.json"

_EGRESS_LISTS = (
    _REPO / "deploy/hosted/controller/src/switch_hosted_controller/egress_lists.py"
)


def _console_support() -> dict[str, Any]:
    support: dict[str, Any] = json.loads(_SUPPORT.read_text())
    return support


def _assigned(module: ast.Module, name: str) -> ast.expr:
    for node in module.body:
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                assert node.value is not None
                return node.value
    raise AssertionError(f"{name} is not assigned in {_EGRESS_LISTS}")


def _flagged_part_names(module: ast.Module) -> set[str]:
    """The flagged providers' parts: those on the agents' login
    (`PROVIDER_PARTS`) and those on a split box's controller login alone
    (`CONTROLLER_PROVIDER_PARTS`, for a sign-in the controller runs)."""
    agents: tuple[str, ...] = ast.literal_eval(_assigned(module, "PROVIDER_PARTS"))
    controller: tuple[str, ...] = ast.literal_eval(
        _assigned(module, "CONTROLLER_PROVIDER_PARTS")
    )
    return set(agents) | set(controller)


def _every_box_egress_hosts(flagged: bool) -> frozenset[str]:
    """The hosts on the egress parts every box has: `PARTS` but the optional
    ones a box switches on, and but the flagged providers' own parts unless
    `flagged`, as a deployment with `additional_agent_providers` on has them."""
    module = ast.parse(_EGRESS_LISTS.read_text())
    parts: dict[str, tuple[str, ...]] = ast.literal_eval(_assigned(module, "PARTS"))
    optional = _assigned(module, "OPTIONAL_PARTS")
    assert isinstance(optional, ast.BinOp) and isinstance(optional.op, ast.Sub)
    not_optional: set[str] = ast.literal_eval(optional.right)
    names = not_optional if flagged else not_optional - _flagged_part_names(module)
    return frozenset(host for name in names for host in parts[name])


def _flagged_provider_parts() -> dict[str, tuple[str, ...]]:
    module = ast.parse(_EGRESS_LISTS.read_text())
    parts: dict[str, tuple[str, ...]] = ast.literal_eval(_assigned(module, "PARTS"))
    return {name: parts[name] for name in _flagged_part_names(module)}


def test_switch_console_names_the_same_providers() -> None:
    assert list(_console_support()) == provider_ids()


@pytest.mark.parametrize("provider", agent_providers(), ids=lambda p: p.id)
def test_each_providers_support_is_switch_consoles(provider: Any) -> None:
    console = _console_support()[provider.id]
    proxy_host = None
    if console["cloud"] is not None:
        proxy_host = console["cloud"].pop("sign_in_proxy_host")
    assert {**capabilities_wire(provider), **auto_mode_wire(provider)} == console
    if provider.cloud is not None and proxy_host is not None:
        # The box asks its proxy for this host before a browser sign-in.
        assert proxy_host in provider.cloud.egress_hosts
    if provider.cloud is not None and provider.cloud.browser_sign_in:
        assert proxy_host is not None


@pytest.mark.parametrize(
    "provider",
    [p for p in agent_providers() if p.cloud is not None],
    ids=lambda p: p.id,
)
def test_each_cloud_providers_hosts_are_on_every_boxs_egress_list(
    provider: Any,
) -> None:
    # A flagged provider's hosts are on every box's list only where its flag
    # is on; every other provider's are on every box's list, flag or not.
    assert provider.cloud is not None
    hosts = _every_box_egress_hosts(flagged=provider.flag is not None)
    missing = set(provider.cloud.egress_hosts) - hosts
    assert not missing, (
        f"{provider.id} reaches {sorted(missing)} from a box, which no egress part "
        "every box has lets out"
    )


def test_the_flagged_providers_egress_parts_open_only_their_hosts() -> None:
    # With `additional_agent_providers` off, a box's list is as before the
    # flagged providers: their parts carry only flagged providers' hosts, so
    # leaving them off takes nothing from a provider every deployment offers.
    flagged_hosts = {
        host
        for p in agent_providers()
        if p.flag is not None and p.cloud is not None
        for host in p.cloud.egress_hosts
    }
    for name, hosts in _flagged_provider_parts().items():
        assert set(hosts) <= flagged_hosts, name
    for p in agent_providers():
        if p.flag is None and p.cloud is not None:
            assert set(p.cloud.egress_hosts) <= _every_box_egress_hosts(flagged=False)


@pytest.mark.parametrize("provider", agent_providers(), ids=lambda p: p.id)
def test_each_providers_support_agrees_with_itself(provider: Any) -> None:
    if provider.local_sign_in:
        # This computer's sign-in is given as its sign-in file.
        assert "auth-json" in provider.login_kinds
    if provider.cloud is not None:
        # A browser sign-in a box offers is one a machine has, but one only a
        # box keeps (Qwen Code's: a machine of the person's own signs in in
        # Qwen itself).
        if provider.cloud.browser_sign_in and not kept_on_box(provider.id):
            assert provider.browser_sign_in is not None
        assert set(provider.cloud.login_kinds) <= set(provider.login_kinds)
        assert provider.cloud.egress_hosts
        # A box signs it in through a browser, or with a login it is given.
        assert provider.cloud.browser_sign_in or provider.cloud.login_kinds
        # A model key on a box names the model providers whose key it takes,
        # which the gateway may front beyond what the CLI takes on a machine
        # of the person's own; a provider with none may still sign in with
        # the box's model logins (Claude Code).
        takes_model_key = "model-key" in provider.cloud.login_kinds
        if takes_model_key:
            assert provider.model_key is not None
            assert provider.cloud.model_providers
        # A kind held other than as `login` says is one a box takes.
        for kind, _mode in provider.cloud.login_modes:
            assert kind in provider.cloud.login_kinds


def test_hosted_metrics_count_every_cloud_provider_by_name() -> None:
    from switch_core.observability.hosted import PROVIDERS

    assert set(PROVIDERS) == {p.id for p in agent_providers() if p.cloud is not None}


_MODEL_KEY_LOGIN = _REPO / "console/packages/agent-providers/src/model-key-login.ts"


def test_a_model_key_login_names_the_model_providers_switch_console_does() -> None:
    text = _MODEL_KEY_LOGIN.read_text()
    listed = text[text.index("export const MODEL_PROVIDERS = [") :]
    listed = listed[: listed.index("]")]
    console = [part.strip().strip("'") for part in listed.split("[", 1)[1].split(",")]
    assert [name for name in console if name] == list(get_args(ModelProvider))


@pytest.mark.parametrize("provider", agent_providers(), ids=lambda p: p.id)
def test_a_provider_takes_a_model_key_exactly_where_it_says_how(provider: Any) -> None:
    assert ("model-key" in provider.login_kinds) == (provider.model_key is not None)


def test_kiro_takes_a_key_or_a_device_flow_on_a_machine_of_your_own_and_is_off_cloud() -> (
    None
):
    kiro = agent_provider("kiro")
    assert kiro.login_kinds == ("api-key",)
    assert kiro.browser_sign_in is not None
    assert kiro.browser_sign_in.account == "AWS Builder ID"
    assert browser_sign_in_offered("kiro", cloud=False)
    assert not browser_sign_in_offered("kiro", cloud=True)
    assert kiro.cloud is None
    assert kiro.flag is not None
    assert {"shell", "read", "write"} <= {tool.name for tool in kiro.tools}


def test_deepseek_harness_takes_its_own_key_or_a_model_key_through_the_gateway_on_cloud() -> (
    None
):
    dsh = agent_provider("deepseek-harness")
    assert dsh.login_kinds == ("api-key", "model-key")
    assert dsh.model_key is not None
    assert dsh.model_key.providers == ("anthropic", "openai", "amazon-bedrock")
    assert dsh.model_key.model == "required"
    assert dsh.browser_sign_in is None
    assert dsh.flag is not None
    assert dsh.cloud is not None
    # The gateway holds its DeepSeek key as well as a model provider's.
    assert dsh.cloud.login == "gateway"
    assert dsh.cloud.login_kinds == ("api-key", "model-key")
    assert dsh.cloud.model_providers == ("anthropic", "openai", "amazon-bedrock")
    assert "api.deepseek.com" in dsh.cloud.egress_hosts


def test_claude_codes_bedrock_login_and_box_model_logins_are_offered_only_with_the_flag() -> (
    None
):
    def claude(on: bool) -> dict[str, Any]:
        served = providers_schema({ADDITIONAL_AGENT_PROVIDERS: on})["providers"]
        return next(p for p in served if p["id"] == "claude")

    off = claude(False)
    assert off["login_kinds"] == ["setup-token", "api-key", "vertex"]
    assert off["cloud"]["login_kinds"] == ["setup-token", "api-key", "vertex"]
    assert off["cloud"]["model_providers"] == []
    on = claude(True)
    assert "bedrock" in on["login_kinds"]
    assert "bedrock" in on["cloud"]["login_kinds"]
    assert on["cloud"]["model_providers"] == ["anthropic", "vertex", "amazon-bedrock"]
    # With the flag off no flagged provider is served at all, so none of the
    # new model providers is either.
    ids = {
        p["id"]
        for p in providers_schema({ADDITIONAL_AGENT_PROVIDERS: False})["providers"]
    }
    assert not ids & {"goose", "pi", "qwen", "cline", "junie"}


def test_antigravitys_box_vertex_login_and_gemini_key_are_offered_only_with_the_flag() -> (
    None
):
    def antigravity(on: bool) -> dict[str, Any]:
        served = providers_schema({ADDITIONAL_AGENT_PROVIDERS: on})["providers"]
        return next(p for p in served if p["id"] == "antigravity")

    # Its own Vertex AI login is offered on every server, on a machine and on a box.
    off = antigravity(False)
    assert off["login_kinds"] == ["auth-json", "vertex"]
    assert off["cloud"]["login_kinds"] == ["vertex"]
    assert off["cloud"]["model_providers"] == []
    # Its box model login and its Gemini API key only with the flag on.
    on = antigravity(True)
    assert on["login_kinds"] == ["auth-json", "vertex", "api-key"]
    assert on["cloud"]["login_kinds"] == ["vertex", "api-key"]
    assert on["cloud"]["login_modes"] == {"vertex": "gateway", "api-key": "gateway"}
    assert on["cloud"]["model_providers"] == ["vertex"]


def test_cursors_box_api_key_is_offered_only_with_the_flag() -> None:
    def cursor(on: bool) -> dict[str, Any]:
        served = providers_schema({ADDITIONAL_AGENT_PROVIDERS: on})["providers"]
        return next(p for p in served if p["id"] == "cursor")

    # A Cursor API key on a machine of the person's own is offered on every
    # server; on a box (a person's own or a service account's) only with the
    # flag on, beside the browser sign-in the box keeps.
    off = cursor(False)
    assert off["login_kinds"] == ["api-key"]
    assert off["cloud"]["login_kinds"] == []
    assert off["cloud"]["browser_sign_in"] is True
    on = cursor(True)
    assert on["login_kinds"] == ["api-key"]
    assert on["cloud"]["login_kinds"] == ["api-key"]


def test_pi_and_cline_sign_in_to_chatgpt_through_a_browser_on_a_box_alone() -> None:
    for provider in ("pi", "cline"):
        assert browser_sign_in_offered(provider, cloud=True)
        assert not browser_sign_in_offered(provider, cloud=False)
        served = next(
            p
            for p in providers_schema({ADDITIONAL_AGENT_PROVIDERS: True})["providers"]
            if p["id"] == provider
        )
        assert served["browser_sign_in"] == {"account": "ChatGPT", "cloud_only": True}
        assert served["cloud"]["browser_sign_in"] is True
    codex = next(
        p
        for p in providers_schema({ADDITIONAL_AGENT_PROVIDERS: True})["providers"]
        if p["id"] == "codex"
    )
    assert codex["browser_sign_in"] == {"account": "ChatGPT"}
    assert agent_provider("pi").login_kinds == ("model-key", "api-key")


def test_opencodes_model_keys_are_offered_only_with_the_flag() -> None:
    def opencode(on: bool) -> dict[str, Any]:
        served = providers_schema({ADDITIONAL_AGENT_PROVIDERS: on})["providers"]
        return next(p for p in served if p["id"] == "opencode")

    # As before them with the flag off: an OpenCode Go key, or a sign-in file.
    off = opencode(False)
    assert off["login_kinds"] == ["api-key", "auth-json"]
    assert off["model_key"] is None
    assert off["cloud"]["login_kinds"] == ["api-key"]
    assert off["cloud"]["model_providers"] == []
    on = opencode(True)
    assert on["login_kinds"] == ["api-key", "auth-json", "model-key"]
    assert on["model_key"]["providers"] == ["anthropic", "openrouter", "amazon-bedrock"]
    assert on["cloud"]["login_kinds"] == ["api-key", "model-key"]
    assert on["cloud"]["model_providers"] == [
        "anthropic",
        "openrouter",
        "amazon-bedrock",
        "vertex",
    ]


@pytest.mark.parametrize(
    ("provider", "model_providers"),
    [
        (
            "goose",
            (
                "anthropic",
                "openai",
                "google",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        (
            "qwen",
            (
                "anthropic",
                "openai",
                "google",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        (
            "cline",
            (
                "anthropic",
                "openai",
                "google",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        (
            "pi",
            (
                "anthropic",
                "openai",
                "google",
                "vertex",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        (
            "junie",
            (
                "anthropic",
                "openai",
                "google",
                "vertex",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        ("mistral-vibe", ("anthropic", "openai", "amazon-bedrock")),
        ("deepseek-harness", ("anthropic", "openai", "amazon-bedrock")),
        ("hermes", ("anthropic", "openai", "amazon-bedrock")),
    ],
)
def test_each_cli_takes_on_cloud_the_model_providers_the_matrix_verified(
    provider: str, model_providers: tuple[str, ...]
) -> None:
    cloud = agent_provider(provider).cloud
    assert cloud is not None
    assert cloud.model_providers == model_providers
    assert "model-key" in cloud.login_kinds
    if provider in ("junie", "mistral-vibe"):
        # Their vendor's own key stays kept; the model key goes through the gateway.
        assert cloud.login == "kept"
        assert dict(cloud.login_modes) == {"model-key": "gateway"}
    if provider == "cline":
        # Its vendor's own key stays kept; the model key and its ChatGPT
        # sign-in go through the gateway.
        assert cloud.login == "gateway"
        assert dict(cloud.login_modes) == {"api-key": "kept"}
