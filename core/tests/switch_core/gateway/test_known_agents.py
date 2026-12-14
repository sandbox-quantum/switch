from __future__ import annotations

from types import SimpleNamespace

import pytest

from switch_core.bridges.agent.protocol.types import (
    CommandCapabilities,
    IntegrationProfile,
)
from switch_core.gateway.known_agents import (
    ClaudeCodeKnownAgent,
    ClaudeCodeOptions,
    GenericAgentOptions,
    known_agent_for,
    known_agents,
)

CLAUDE = known_agents()["claude-code"]
CODEX = known_agents()["codex"]
OPENCODE = known_agents()["opencode"]
ANTIGRAVITY = known_agents()["antigravity"]
CURSOR = known_agents()["cursor"]


def _agent(metadata: dict | None) -> SimpleNamespace:
    return SimpleNamespace(name="claude-code.test", metadata_=metadata)


class TestBuildProfileConnectionModel:
    def test_auto_session_takes_precedence_without_channels(self) -> None:
        # Auto-spawn is driven by the connector's HTTP notification watch and a
        # pull-on-connect, not a live channel push, so auto_session applies even
        # when channels are disabled.
        profile = CLAUDE.build_profile(
            ClaudeCodeOptions(channels_enabled=False, auto_session=True)
        )
        assert profile.connection_model == "auto_session"

    def test_channels_disabled_without_auto_session_is_session_passive(self) -> None:
        profile = CLAUDE.build_profile(ClaudeCodeOptions(channels_enabled=False))
        assert profile.connection_model == "session_passive"

    def test_auto_session_defaults_off(self) -> None:
        assert ClaudeCodeOptions(channels_enabled=True).auto_session is False


class TestCodexKnownAgent:
    def test_channels_enabled_is_dropped_not_offered_as_an_option(self) -> None:
        # Switch Console sends channels_enabled for every provider, so registration
        # must still accept it — but Codex has no channel, so it is not a field.
        # The gateway renders the options form from this schema; a declared field
        # would be an interactive control that changes nothing.
        assert (
            "channels_enabled"
            not in GenericAgentOptions.model_json_schema()["properties"]
        )

        opts = GenericAgentOptions.model_validate({"channels_enabled": False})
        assert "channels_enabled" not in opts.model_dump()
        assert CODEX.build_profile(opts).connection_model == "session_addressable"


class TestKnownAgentFor:
    def test_round_trips_claude_code_options(self) -> None:
        agent = _agent(
            {
                "known_agent_type": "claude-code",
                "known_agent_options": {
                    "channels_enabled": False,
                    "repo_dir": "/tmp/r",
                },
            }
        )
        result = known_agent_for(agent)
        assert result is not None
        spec, options = result
        assert isinstance(spec, ClaudeCodeKnownAgent)
        assert isinstance(options, ClaudeCodeOptions)
        assert options.channels_enabled is False
        assert options.repo_dir == "/tmp/r"

    def test_round_trips_subagent_name(self) -> None:
        agent = _agent(
            {
                "known_agent_type": "claude-code",
                "known_agent_options": {
                    "channels_enabled": True,
                    "repo_dir": "/tmp/r",
                    "subagent_name": "seo-writer",
                },
            }
        )
        result = known_agent_for(agent)
        assert result is not None
        _, options = result
        assert isinstance(options, ClaudeCodeOptions)
        assert options.subagent_name == "seo-writer"

    def test_returns_none_when_metadata_missing(self) -> None:
        assert known_agent_for(_agent(None)) is None
        assert known_agent_for(_agent({})) is None

    def test_returns_none_for_unknown_agent_type(self) -> None:
        agent = _agent({"known_agent_type": "made-up"})
        assert known_agent_for(agent) is None

    def test_returns_none_when_agent_type_is_not_a_string(self) -> None:
        agent = _agent({"known_agent_type": 42})
        assert known_agent_for(agent) is None

    def test_returns_none_for_non_dict_metadata(self) -> None:
        # JSONB columns can hold any JSON value; some pre-existing rows
        # stored a list. Tolerate non-dict metadata.
        agent = _agent([])  # type: ignore[arg-type]
        assert known_agent_for(agent) is None

    def test_uses_option_defaults_when_options_missing(self) -> None:
        agent = _agent({"known_agent_type": "claude-code"})
        result = known_agent_for(agent)
        assert result is not None
        _, options = result
        assert isinstance(options, ClaudeCodeOptions)
        assert options.channels_enabled is True
        assert options.repo_dir is None


class TestBlankOptionsAreNormalised:
    @pytest.mark.parametrize(
        ("options_cls", "field"),
        [
            (ClaudeCodeOptions, "repo_dir"),
            (ClaudeCodeOptions, "subagent_name"),
            (GenericAgentOptions, "repo_dir"),
        ],
    )
    def test_blank_string_becomes_none(self, options_cls: type, field: str) -> None:
        # The gateway edit form submits "" when a field is cleared.
        assert getattr(options_cls.model_validate({field: " "}), field) is None


_SESSION_DEPENDENT = CommandCapabilities(
    reset="session_dependent",
    compact="session_dependent",
    interrupt="session_dependent",
)


@pytest.mark.parametrize(
    ("known_agent_type", "connector_type", "tools", "reported"),
    [
        (
            "claude-code",
            "Claude Code",
            [
                "Bash",
                "Edit",
                "Write",
                "Read",
                "Glob",
                "Grep",
                "NotebookEdit",
                "Agent",
                "WebFetch",
                "WebSearch",
                "Monitor",
                "Skill",
            ],
            ["tool_calls"],
        ),
        ("codex", "Codex CLI", ["Shell", "ApplyPatch", "Read"], []),
        (
            "opencode",
            "OpenCode CLI",
            [
                "Bash",
                "Edit",
                "Write",
                "Read",
                "Grep",
                "Glob",
                "List",
                "WebFetch",
                "Task",
            ],
            [],
        ),
        (
            "antigravity",
            "Antigravity CLI",
            [
                "run_command",
                "write_to_file",
                "replace_file_content",
                "multi_replace_file_content",
                "view_file",
                "grep_search",
                "find_by_name",
                "list_dir",
                "read_url_content",
                "search_web",
                "call_mcp_tool",
                "invoke_subagent",
            ],
            [],
        ),
        (
            "cursor",
            "Cursor CLI",
            ["shell", "read_file", "write", "str_replace", "grep", "glob"],
            [],
        ),
        (
            "deepseek-harness",
            "DeepSeek Harness",
            [
                "bash",
                "pwsh",
                "read",
                "write",
                "edit",
                "grep",
                "glob",
                "web_fetch",
                "web_search",
                "todo_write",
                "subagent",
            ],
            [],
        ),
        ("pi", "Pi", ["read", "bash", "edit", "write"], []),
        (
            "copilot",
            "GitHub Copilot CLI",
            ["bash", "view", "create", "edit", "grep", "glob", "task"],
            [],
        ),
        (
            "kiro",
            "Kiro CLI",
            [
                "shell",
                "read",
                "write",
                "glob",
                "grep",
                "code",
                "web_search",
                "web_fetch",
                "use_aws",
                "subagent",
                "task",
                "knowledge",
            ],
            [],
        ),
        (
            "junie",
            "Junie CLI",
            [
                "Bash",
                "Edit",
                "Write",
                "Read",
                "Grep",
                "Glob",
                "WebSearch",
            ],
            [],
        ),
        (
            "hermes",
            "Hermes CLI",
            [
                "terminal",
                "execute_code",
                "write_file",
                "patch",
                "read_file",
                "search_files",
                "web_search",
                "web_extract",
                "delegate_task",
            ],
            [],
        ),
    ],
)
def test_every_stored_known_agent_type_resolves_as_before(
    known_agent_type: str, connector_type: str, tools: list[str], reported: list[str]
) -> None:
    """Agents carry their `known_agent_type` and options in metadata; each one
    already stored must keep resolving to the same connector type, tools and
    profile."""
    for auto_session in (False, True):
        agent = _agent(
            {
                "known_agent_type": known_agent_type,
                "known_agent_options": {"auto_session": auto_session, "repo_dir": "/r"},
            }
        )
        resolved = known_agent_for(agent)
        assert resolved is not None
        spec, options = resolved
        assert spec.connector_type == connector_type
        assert [tool.name for tool in spec.tools] == tools
        assert spec.models == []
        assert options.model_dump()["repo_dir"] == "/r"
        assert spec.build_profile(options) == IntegrationProfile(
            connection_model="auto_session" if auto_session else "session_addressable",
            message_exchange=True,
            pre_invocation_mediation=[],
            post_invocation_mediation=[],
            event_reporting=reported,
            command_capabilities=_SESSION_DEPENDENT,
        )
