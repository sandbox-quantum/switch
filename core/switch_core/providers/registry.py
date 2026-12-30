"""The agent CLIs Switch runs: one entry per provider, and the only list of them.

Everything else that depends on which providers exist — definition
validation, the known-agent specs agents register through, advanced
configuration, the gateway's provider list — reads this table through the
functions below. Adding a provider is adding an entry; one with no advanced
settings or tools needs only an `id`, a `label`, its sign-in command and the
feature flag that offers it (None for none). What a client is offered and what
a new agent may name are the providers whose flag is on
(`offered_providers()`); everything that reads an agent already defined sees
them all. A provider with a `variant` is named, signed in and given a browser
sign-in account by the variant where its flag is on (`provider_with_flags()`,
which `offered_providers()` applies).

What Switch can do for a provider beyond running it is data on its entry too:
the logins it can be given (`login_kinds`), its browser sign-in
(`browser_sign_in`), Switch Cloud (`cloud`) and sending this computer's sign-in
(`local_sign_in`). A provider opts into each by setting the field; nothing
else in core lists providers for them. Switch Console's runtime registry holds
the same fields, which a test holds equal.

Read the table through `agent_providers()` / `agent_provider()` rather than
importing `AGENT_PROVIDERS`, so every reader sees the same table.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Annotated, Any, Literal

from pydantic import AfterValidator

from switch_core.bridges.agent.protocol.types import ToolSpec
from switch_core.feature_flags import ADDITIONAL_AGENT_PROVIDERS, GROK_BUILD
from switch_core.providers.advanced_fields import (
    ANTIGRAVITY_FIELDS,
    CLAUDE_FIELDS,
    CODEX_FIELDS,
    OPENCODE_FIELDS,
    PI_FIELDS,
    AdvancedField,
)


class UnknownProvider(ValueError):
    pass


LoginKind = Literal[
    "setup-token", "api-key", "auth-json", "vertex", "model-key", "bedrock"
]
"""A kind of login Switch can give a machine for a provider, sealed to that
machine (`management/sealed_logins.py`): a Claude setup token, an API key, the
CLI's own sign-in file, a Google Vertex AI login, a model provider's key
(`model-key`, see `ModelKeySupport`), or (Claude) an Amazon Bedrock API key
(`bedrock`)."""

ModelProvider = Literal[
    "anthropic",
    "openai",
    "google",
    "openrouter",
    "amazon-bedrock",
    "xai",
    "groq",
    "vertex",
]
"""A model provider a `model-key` login can be for. Switch Console's
`MODEL_PROVIDERS` (`agent-providers/src/model-key-login.ts`) is the same."""


@dataclass(frozen=True)
class ModelKeySupport:
    """How a provider's CLI takes a `model-key` login: a model provider's own
    key, and maybe the model, rather than an account of the CLI's own. The
    login is sealed like any other, as JSON (`{"v": 1, "provider", "key",
    "model"?, "baseUrl"?, "region"?}`); Switch Console's `modelKey` on the
    provider's runtime is the same, which a test holds this to."""

    providers: tuple[ModelProvider, ...]
    """The model providers it can use with a key, in the order offered."""

    model: Literal["required", "optional", "none"]
    """Whether the login names a model: `required` where the CLI will not
    start without one, `none` where the agent's own model setting chooses."""

    base_url: bool
    """Whether it can be pointed at another endpoint that speaks Anthropic's
    or OpenAI's API (a gateway, a proxy, an OpenAI-compatible server)."""


@dataclass(frozen=True)
class BrowserSignIn:
    """The machine's controller can sign the provider in through a browser
    for someone elsewhere (`provider.login` with `method: "browser"`): it runs
    the CLI's own sign-in, relays the page and code, and keeps the login it
    ends with. Switch Console's `browserSignIn` on the provider's runtime is
    the same, which a test holds this to."""

    account: str
    """Whose account the person signs in with, as the forms name it:
    "ChatGPT" for Codex, "Google" for Antigravity."""

    cloud_only: bool = False
    """Whether only a Switch Cloud box signs it in this way (with
    `CloudSupport.browser_sign_in`), as only its provider gateway can use the
    login the sign-in ends with: Pi's and Cline's ChatGPT sign-in."""


@dataclass(frozen=True)
class CloudSupport:
    """How the provider runs on a Switch Cloud box. Switch Console's `box` on
    the provider's runtime is the same, but for `egress_hosts`, which a test
    holds this to."""

    login: Literal["gateway", "kept"]
    """Where its login is held on a box. `gateway`: the controller's provider
    gateway holds it, and the agents' CLI gets only a base URL on the gateway
    and an opaque token. `kept`: the gateway can't front the CLI's API, so the
    agents' CLI holds the login itself, where they could read it (a risk
    accepted, as a box is one person's and the login that person's own). A
    browser sign-in's files are kept in the agents' home, and removing them
    signs the provider out on the box (`provider.sign_out`); a given key
    (`login_kinds`) goes in the agents' environment, and is withdrawn like any
    given login."""

    browser_sign_in: bool
    """Whether a box signs it in through a browser. Needs `browser_sign_in`
    on the provider."""

    login_kinds: tuple[LoginKind, ...]
    """The logins a box may be given for it, in the order offered: for a
    `gateway` provider, only those the gateway fronts."""

    egress_hosts: tuple[str, ...]
    """The hosts its CLI and its sign-in reach from a box. A test holds each
    to a part of the hosted egress lists
    (`deploy/hosted/controller/.../egress_lists.py`)."""

    model_providers: tuple[ModelProvider, ...] = ()
    """For a `model-key` login on a box, the model providers whose key it
    takes: for a `gateway` provider, those the gateway fronts, and never with
    an endpoint of the person's own. Empty where a box takes no model key.
    Each is one its pinned CLI can be pointed at the gateway for (the verified
    matrix of the cloud-model-providers change), which may be more than it
    takes on a machine of the person's own (`model_key.providers`). Also the
    box model logins (`model:<model provider>`) it signs in with when it has
    no login of its own, in the order it prefers them: for a provider that
    takes no model key (Claude Code), only those."""

    login_modes: tuple[tuple[LoginKind, Literal["gateway", "kept"]], ...] = ()
    """Where a kind of login is held when it isn't where `login` says: Cline's
    and Junie's model provider key is fronted by the gateway, while their
    vendor's own key is kept in their agents' environment."""

    browser_sign_in_login: LoginKind | None = None
    """For a `kept` provider whose browser sign-in ends in a login given
    through Switch, as a pasted one is, rather than in files the box keeps:
    that login's kind (Copilot's device sign-in ends in its token, kept as
    its `api-key`). Removing it withdraws it like any given login. Switch
    Console's `box.browserSignInLogin` is the same."""

    flagged_login_kinds: tuple[LoginKind, ...] = ()
    """Kinds of `login_kinds` a box takes only where the provider's
    `flagged_logins` flag is on: a login new on Switch Cloud for a provider
    every deployment offers (Cursor's API key), which a machine of the
    person's own takes either way. Switch Console's
    `FLAGGED_LOGIN_KINDS` (its `boxOnly`) is the same."""


@dataclass(frozen=True)
class ProviderVariant:
    """What a provider is named and signed in with while a feature flag is on,
    in place of its own `label`, `sign_in_command` and browser sign-in
    account. Its id, connector type and known-agent type stay, so the agents
    already on it are unchanged."""

    flag: str
    label: str
    sign_in_command: str
    browser_sign_in_account: str


@dataclass(frozen=True)
class AgentProvider:
    id: str
    """What a definition, a launch and a provider connection name it by."""

    label: str
    """How people see it named."""

    sign_in_command: str | None
    """What its owner runs, on the machine an agent runs on, to sign the CLI
    in: Switch Console's `loginCommand` for the provider, which a test holds
    this to. None where no command is offered (Pi, whose own sign-in offers a
    Claude subscription, which Anthropic does not allow through it): it signs
    in only with a key given through Switch."""

    flag: str | None
    """The feature flag that offers it, or None when every deployment does.
    Off, it is left out of what clients are offered and no new agent may name
    it, but an agent already defined on it keeps running."""

    supports_auto_mode: bool = True
    """Whether it has an automatic review of its own that auto mode turns on:
    one that lets safe actions run and asks before risky ones. False where
    nothing of the provider's reviews an action (Pi, Kiro, Cline, DeepSeek
    Harness), no session mode turns its review on (Hermes), or its interface
    has no such mode (Cursor over ACP): clients do
    not offer auto mode for it, and a new agent on it starts as
    `new_agent_auto_approve` says. Switch Console's `supportsAutoMode` on the
    provider's runtime is the same, which a test holds this to."""

    known_agent_type: str = ""
    """The known-agent spec its agents register through, stored on each agent
    as `known_agent_type`. Defaults to `id`."""

    connector_type: str = ""
    """The connector type its agents register with, stored on each agent row.
    Defaults to `label`."""

    advanced_fields: tuple[AdvancedField, ...] = ()
    """The settings a managed agent of this provider may carry."""

    tools: tuple[ToolSpec, ...] = ()
    """The built-in tools its agents register."""

    login_kinds: tuple[LoginKind, ...] = ()
    """The logins Switch can give a machine for it, in the order offered.
    Empty: none, so its owner signs it in on the machine itself. Switch
    Console's `loginKinds` on the provider's runtime is the same, which a test
    holds this to."""

    browser_sign_in: BrowserSignIn | None = None
    """How a machine's controller signs it in through a browser, or None
    where it can't."""

    cloud: CloudSupport | None = None
    """How it runs on a Switch Cloud box, or None where a box neither installs
    nor runs it."""

    model_key: ModelKeySupport | None = None
    """How it takes a model provider's key (`model-key` in `login_kinds`),
    or None where it takes none."""

    local_sign_in: bool = False
    """Whether Switch Console can send another machine this computer's own
    sign-in for it (the CLI's sign-in file, given as `auth-json`). Switch
    Console's `localSignIn` on the provider's runtime is the same, which a
    test holds this to."""

    new_agent_auto_mode: bool = True
    """Whether a new agent on it starts in auto mode when whoever creates it
    does not say. False where auto mode can run a risky command unasked,
    because nothing reviews it (OpenCode, Droid) or the review lets one
    through (Copilot): room text reaches an agent as a prompt, so anyone who
    can post in its rooms could have commands run on its owner's machine. Such an agent
    starts asking its owner instead, who can still turn auto mode on. Switch
    Console's `newAgentAutoMode` on the provider's runtime is the same, which
    a test holds this to."""

    new_agent_auto_approve: bool = False
    """Whether a new agent on it starts with bypass permissions on when whoever
    creates it does not say. Only for a provider with no auto mode
    (`supports_auto_mode` False) whose agents would otherwise ask before every
    action (Cursor); one with no review of its own starts asking instead.
    Switch Console's `newAgentAutoApprove` on the provider's runtime is the
    same, which a test holds this to."""

    new_agent_auto_approve_on_cloud: bool = False
    """Whether a new agent on it starts with bypass permissions on when it is
    placed on a Switch Cloud machine and whoever creates it does not say, as
    `new_agent_auto_approve` does everywhere. Only for a provider with no auto
    mode (Pi): on a cloud box its agents work in the box's own workspace, while
    on a person's own computer they keep asking. Switch Console's
    `newAgentAutoApproveOnCloud` on the provider's runtime is the same, which a
    test holds this to."""

    steers_mid_turn: bool = False
    """Whether a message sent while its agent works can reach the running turn
    (its adapter steers). Where it can't, every such message waits for the
    turn to end, whatever the agent's `mid_turn_delivery` says, so the setting
    is not offered as a choice. Switch Console's `steersMidTurn` on the
    provider's runtime is the same, which a test holds this to."""

    variant: ProviderVariant | None = None
    """What it is while the variant's flag is on. Read it through
    `provider_with_flags`, as `offered_providers` does."""

    flagged_logins: str | None = None
    """For a provider every deployment offers, the flag that offers what is
    marked flagged on it: `flagged_login_kinds`, its box's
    `cloud.flagged_login_kinds` and its box model logins
    (`cloud.model_providers`). Off, `provider_with_flags` leaves them out, so
    the provider is offered exactly as before them."""

    flagged_login_kinds: tuple[LoginKind, ...] = ()
    """Login kinds offered only where `flagged_logins` is on (Claude Code's
    `bedrock`), on a machine and on a box."""

    def __post_init__(self) -> None:
        if (
            self.new_agent_auto_approve or self.new_agent_auto_approve_on_cloud
        ) and self.supports_auto_mode:
            raise ValueError(
                f"{self.id}: only a provider with no auto mode starts new agents "
                "with bypass on"
            )
        if not self.known_agent_type:
            object.__setattr__(self, "known_agent_type", self.id)
        if not self.connector_type:
            object.__setattr__(self, "connector_type", self.label)


AGENT_PROVIDERS: tuple[AgentProvider, ...] = (
    AgentProvider(
        id="claude",
        steers_mid_turn=True,
        label="Claude Code",
        sign_in_command="claude auth login",
        flag=None,
        login_kinds=("setup-token", "api-key", "vertex", "bedrock"),
        browser_sign_in=BrowserSignIn(account="Claude"),
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=True,
            login_kinds=("setup-token", "api-key", "vertex", "bedrock"),
            # Bedrock's and Vertex AI's regional hosts are on the same
            # `ai-providers` egress part, one per region the gateway calls.
            egress_hosts=(
                "api.anthropic.com",
                "platform.claude.com",
                "aiplatform.googleapis.com",
                "oauth2.googleapis.com",
            ),
            # The box model logins it signs in with: an Anthropic key as its
            # API key, Vertex AI and Bedrock as its own logins.
            model_providers=("anthropic", "vertex", "amazon-bedrock"),
        ),
        # Bedrock and box model logins are new on a GA provider: only where
        # `additional_agent_providers` is on.
        flagged_logins=ADDITIONAL_AGENT_PROVIDERS,
        flagged_login_kinds=("bedrock",),
        known_agent_type="claude-code",
        advanced_fields=CLAUDE_FIELDS,
        tools=(
            ToolSpec(name="Bash", description="Executes shell commands"),
            ToolSpec(name="Edit", description="Makes targeted edits to files"),
            ToolSpec(name="Write", description="Creates or overwrites files"),
            ToolSpec(name="Read", description="Reads file contents"),
            ToolSpec(name="Glob", description="Finds files by name pattern"),
            ToolSpec(name="Grep", description="Searches file contents for patterns"),
            ToolSpec(
                name="NotebookEdit", description="Modifies Jupyter notebook cells"
            ),
            ToolSpec(name="Agent", description="Spawns a subagent to handle a task"),
            ToolSpec(name="WebFetch", description="Fetches and processes web content"),
            ToolSpec(name="WebSearch", description="Performs web searches"),
            ToolSpec(name="Monitor", description="Runs background watch commands"),
            ToolSpec(name="Skill", description="Executes a skill"),
        ),
    ),
    AgentProvider(
        id="codex",
        steers_mid_turn=True,
        label="Codex",
        sign_in_command="codex login",
        flag=None,
        login_kinds=("api-key", "auth-json"),
        browser_sign_in=BrowserSignIn(account="ChatGPT"),
        # A ChatGPT sign-in is given on a box through the browser alone.
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=True,
            login_kinds=("api-key",),
            egress_hosts=("api.openai.com", "chatgpt.com", "auth.openai.com"),
        ),
        local_sign_in=True,
        connector_type="Codex CLI",
        advanced_fields=CODEX_FIELDS,
        tools=(
            ToolSpec(name="Shell", description="Executes shell commands"),
            ToolSpec(name="ApplyPatch", description="Applies patches to files"),
            ToolSpec(name="Read", description="Reads file contents"),
        ),
    ),
    AgentProvider(
        id="opencode",
        steers_mid_turn=True,
        label="OpenCode",
        sign_in_command="opencode auth login",
        flag=None,
        login_kinds=("api-key", "auth-json", "model-key"),
        browser_sign_in=BrowserSignIn(account="ChatGPT"),
        # On a box it signs in with an OpenCode Go API key, or a model
        # provider's key the gateway fronts; a ChatGPT sign-in given before is
        # still fronted, hence its OpenAI hosts. Bedrock's and Vertex AI's
        # regional hosts are on the same `ai-providers` part.
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=False,
            login_kinds=("api-key", "model-key"),
            egress_hosts=(
                "opencode.ai",
                "chatgpt.com",
                "auth.openai.com",
                "api.anthropic.com",
                "openrouter.ai",
                "aiplatform.googleapis.com",
                "oauth2.googleapis.com",
            ),
            # Vertex AI: OpenCode's Gemini models, through its express mode.
            model_providers=("anthropic", "openrouter", "amazon-bedrock", "vertex"),
        ),
        model_key=ModelKeySupport(
            providers=("anthropic", "openrouter", "amazon-bedrock"),
            model="optional",
            base_url=False,
        ),
        # Its model provider keys and box model logins are new on a GA
        # provider: only where `additional_agent_providers` is on.
        flagged_logins=ADDITIONAL_AGENT_PROVIDERS,
        flagged_login_kinds=("model-key",),
        local_sign_in=True,
        connector_type="OpenCode CLI",
        advanced_fields=OPENCODE_FIELDS,
        # OpenCode's auto mode answers every permission ask itself, as its own
        # `--auto` does: no person and no classifier sees a command first.
        new_agent_auto_mode=False,
        tools=(
            ToolSpec(name="Bash", description="Executes shell commands"),
            ToolSpec(name="Edit", description="Edits existing files"),
            ToolSpec(name="Write", description="Writes new files"),
            ToolSpec(name="Read", description="Reads file contents"),
            ToolSpec(name="Grep", description="Searches file contents"),
            ToolSpec(name="Glob", description="Finds files by pattern"),
            ToolSpec(name="List", description="Lists directory contents"),
            ToolSpec(name="WebFetch", description="Fetches web pages"),
            ToolSpec(name="Task", description="Spawns a sub-agent"),
        ),
    ),
    AgentProvider(
        id="antigravity",
        steers_mid_turn=True,
        label="Antigravity",
        sign_in_command="agy acp --login",
        flag=None,
        login_kinds=("auth-json", "vertex", "api-key"),
        browser_sign_in=BrowserSignIn(account="Google"),
        cloud=CloudSupport(
            login="kept",
            browser_sign_in=True,
            # Its Google sign-in is kept in the agents' home; a Vertex AI
            # login is fronted by the gateway, which calls Vertex at global,
            # and a Gemini API key too, which it calls the Gemini API with.
            login_kinds=("vertex", "api-key"),
            egress_hosts=(
                "oauth2.googleapis.com",
                "www.googleapis.com",
                "cloudcode-pa.googleapis.com",
                "aiplatform.googleapis.com",
                "generativelanguage.googleapis.com",
            ),
            model_providers=("vertex",),
            login_modes=(("vertex", "gateway"), ("api-key", "gateway")),
        ),
        # Its box model login and its Gemini API key are new on a GA
        # provider: only where `additional_agent_providers` is on.
        flagged_logins=ADDITIONAL_AGENT_PROVIDERS,
        flagged_login_kinds=("api-key",),
        local_sign_in=True,
        connector_type="Antigravity CLI",
        advanced_fields=ANTIGRAVITY_FIELDS,
        tools=(
            ToolSpec(name="run_command", description="Executes shell commands"),
            ToolSpec(name="write_to_file", description="Writes files"),
            ToolSpec(name="replace_file_content", description="Edits existing files"),
            ToolSpec(
                name="multi_replace_file_content",
                description="Applies several edits to one file",
            ),
            ToolSpec(name="view_file", description="Reads file contents"),
            ToolSpec(name="grep_search", description="Searches file contents"),
            ToolSpec(name="find_by_name", description="Finds files by pattern"),
            ToolSpec(name="list_dir", description="Lists directory contents"),
            ToolSpec(name="read_url_content", description="Fetches web pages"),
            ToolSpec(name="search_web", description="Searches the web"),
            ToolSpec(name="call_mcp_tool", description="Calls a tool on an MCP server"),
            ToolSpec(name="invoke_subagent", description="Delegates to a subagent"),
        ),
    ),
    AgentProvider(
        id="cursor",
        supports_auto_mode=False,
        new_agent_auto_approve=True,
        label="Cursor CLI",
        sign_in_command="agent login",
        flag=None,
        # Cursor became Grok Build on 2026-11-30. With the flag on its machines
        # run `grok` or Cursor's `agent` (a Switch Cloud box still has Cursor's
        # CLI); the id and the connector type stay, as both are stored on its
        # agents.
        variant=ProviderVariant(
            flag=GROK_BUILD,
            label="Grok Build (formerly Cursor)",
            sign_in_command="grok login",
            browser_sign_in_account="Grok or Cursor",
        ),
        login_kinds=("api-key",),
        browser_sign_in=BrowserSignIn(account="Cursor"),
        cloud=CloudSupport(
            login="kept",
            browser_sign_in=True,
            # Its browser sign-in is kept in the agents' home; an API key (a
            # person's own, or a team's service account's) in their
            # environment, new on Switch Cloud and so only with the flag on.
            login_kinds=("api-key",),
            flagged_login_kinds=("api-key",),
            egress_hosts=(
                "api2.cursor.sh",
                "api5.cursor.sh",
                "agent.api5.cursor.sh",
                "agentn.api5.cursor.sh",
                "agent.us.api5.cursor.sh",
                "agentn.us.api5.cursor.sh",
                "agent.global.api5.cursor.sh",
                "agentn.global.api5.cursor.sh",
            ),
        ),
        flagged_logins=ADDITIONAL_AGENT_PROVIDERS,
        tools=(
            ToolSpec(name="shell", description="Executes shell commands"),
            ToolSpec(name="read_file", description="Reads file contents"),
            ToolSpec(name="write", description="Writes files"),
            ToolSpec(name="str_replace", description="Edits existing files"),
            ToolSpec(name="grep", description="Searches file contents"),
            ToolSpec(name="glob", description="Finds files by pattern"),
        ),
    ),
    AgentProvider(
        id="deepseek-harness",
        label="DeepSeek Harness",
        sign_in_command="dsh web",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        # Its `auto` permission preset is reserved, not built: Switch's own
        # gate asks before every tool that does more than read.
        supports_auto_mode=False,
        # A DeepSeek API key, or a model provider's key of one's own, routed
        # through the pi-ai adapter dsh ships.
        login_kinds=("api-key", "model-key"),
        model_key=ModelKeySupport(
            providers=("anthropic", "openai", "amazon-bedrock"),
            model="required",
            base_url=True,
        ),
        # On a box the gateway holds either: a DeepSeek key, dsh pointed at
        # the gateway as DeepSeek's Anthropic-shaped API, or a model
        # provider's key, the gateway as that provider's endpoint.
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=False,
            login_kinds=("api-key", "model-key"),
            # DeepSeek's API and the model providers the gateway calls for
            # it. Bedrock's regional hosts are on the same `ai-providers` part.
            egress_hosts=("api.deepseek.com", "api.anthropic.com", "api.openai.com"),
            model_providers=("anthropic", "openai", "amazon-bedrock"),
        ),
        tools=(
            ToolSpec(name="bash", description="Executes shell commands"),
            ToolSpec(name="pwsh", description="Executes PowerShell commands"),
            ToolSpec(name="read", description="Reads file contents"),
            ToolSpec(name="write", description="Writes files"),
            ToolSpec(name="edit", description="Edits existing files"),
            ToolSpec(name="grep", description="Searches file contents"),
            ToolSpec(name="glob", description="Finds files by pattern"),
            ToolSpec(name="web_fetch", description="Fetches web pages"),
            ToolSpec(name="web_search", description="Searches the web"),
            ToolSpec(name="todo_write", description="Keeps a task list"),
            ToolSpec(name="subagent", description="Delegates to a subagent"),
        ),
    ),
    AgentProvider(
        id="pi",
        steers_mid_turn=True,
        label="Pi",
        advanced_fields=PI_FIELDS,
        # Never Pi's own `/login`: it offers a Claude Pro or Max subscription.
        sign_in_command=None,
        flag=ADDITIONAL_AGENT_PROVIDERS,
        # Pi never asks before a tool runs; only Switch's own gate does.
        supports_auto_mode=False,
        # With no review to turn on, asking before every command was judged
        # too much on a Switch Cloud box, where it works in the box's own
        # workspace; on a person's own computer it keeps asking.
        new_agent_auto_approve_on_cloud=True,
        # A model provider's key, or an OpenCode Go key (`api-key`): never a
        # Claude Free, Pro or Max login.
        login_kinds=("model-key", "api-key"),
        model_key=ModelKeySupport(
            providers=(
                "anthropic",
                "openai",
                "google",
                "openrouter",
                "amazon-bedrock",
                "xai",
                "groq",
            ),
            model="optional",
            base_url=True,
        ),
        # On a box also a ChatGPT subscription, signed in with Codex's sign-in
        # and renewed by the gateway as Codex's is.
        browser_sign_in=BrowserSignIn(account="ChatGPT", cloud_only=True),
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=True,
            login_kinds=("model-key", "api-key"),
            # The gateway holds the person's model provider key, and Pi gets
            # the gateway as that provider's base URL (through the Switch
            # extension its sessions load) and an opaque token. Bedrock's and
            # Vertex AI's regional hosts are on the same `ai-providers` part.
            egress_hosts=(
                "api.anthropic.com",
                "api.openai.com",
                "generativelanguage.googleapis.com",
                "aiplatform.googleapis.com",
                "oauth2.googleapis.com",
                "api.x.ai",
                "openrouter.ai",
                "api.groq.com",
                "opencode.ai",
                "chatgpt.com",
                "auth.openai.com",
            ),
            model_providers=(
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
        tools=(
            ToolSpec(name="read", description="Reads file contents"),
            ToolSpec(name="bash", description="Executes shell commands"),
            ToolSpec(name="edit", description="Edits existing files"),
            ToolSpec(name="write", description="Writes files"),
        ),
    ),
    AgentProvider(
        id="copilot",
        label="GitHub Copilot",
        sign_in_command="copilot login",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        # Auto mode is its Assisted permissions: an LLM review approves what
        # it judges safe and asks about the rest. It weighs what the prompt
        # asked, and let an explicitly asked `rm -rf` of a folder through in
        # two of three runs, so a new agent starts asking.
        new_agent_auto_mode=False,
        connector_type="GitHub Copilot CLI",
        # A fine-grained token with the Copilot Requests permission
        # (`COPILOT_GITHUB_TOKEN`), the CLI's documented headless sign-in.
        login_kinds=("api-key",),
        # GitHub's device flow, which ends with the OAuth token it kept,
        # given to the machine as that same token.
        browser_sign_in=BrowserSignIn(account="GitHub"),
        cloud=CloudSupport(
            login="kept",
            # Its device sign-in runs in the box's controller and ends in the
            # token, given and kept in the agents' environment as a pasted
            # one is.
            browser_sign_in=True,
            browser_sign_in_login="api-key",
            login_kinds=("api-key",),
            # GitHub's Copilot allowlist: its API, each plan's API host, and
            # GitHub's API for the token's user; and github.com for the device
            # sign-in, which only the controller's login reaches on a split
            # box (the hosted egress lists' `provider-copilot-sign-in`).
            egress_hosts=(
                "github.com",
                "api.github.com",
                "api.githubcopilot.com",
                "api.individual.githubcopilot.com",
                "api.business.githubcopilot.com",
                "api.enterprise.githubcopilot.com",
                "copilot-proxy.githubusercontent.com",
                "origin-tracker.githubusercontent.com",
            ),
        ),
        tools=(
            ToolSpec(name="bash", description="Executes shell commands"),
            ToolSpec(name="view", description="Reads files and directories"),
            ToolSpec(name="create", description="Creates files"),
            ToolSpec(name="edit", description="Edits existing files"),
            ToolSpec(name="grep", description="Searches file contents"),
            ToolSpec(name="glob", description="Finds files by pattern"),
            ToolSpec(name="task", description="Delegates to a subagent"),
        ),
    ),
    AgentProvider(
        id="kiro",
        label="Kiro CLI",
        sign_in_command="kiro-cli login",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        # Kiro trusts tools by list or not at all; nothing reviews a call.
        supports_auto_mode=False,
        # A Kiro API key (paid Kiro plans only), or its device flow with an
        # AWS Builder ID, which leaves the login on the machine. Kept off
        # Switch Cloud for now (no `cloud`).
        login_kinds=("api-key",),
        browser_sign_in=BrowserSignIn(account="AWS Builder ID"),
        # Its built-in tools, as Kiro CLI 3.10.0's own tool reference names them.
        tools=(
            ToolSpec(name="shell", description="Executes shell commands"),
            ToolSpec(name="read", description="Reads files, directories and images"),
            ToolSpec(name="write", description="Creates and edits files"),
            ToolSpec(name="glob", description="Finds files by pattern"),
            ToolSpec(name="grep", description="Searches file contents"),
            ToolSpec(name="code", description="Searches code by symbol and pattern"),
            ToolSpec(name="web_search", description="Searches the web"),
            ToolSpec(name="web_fetch", description="Fetches web pages"),
            ToolSpec(name="use_aws", description="Makes AWS CLI calls"),
            ToolSpec(name="subagent", description="Delegates to subagents"),
            ToolSpec(name="task", description="Keeps a task list"),
            ToolSpec(name="knowledge", description="Keeps knowledge across sessions"),
        ),
    ),
    AgentProvider(
        id="mistral-vibe",
        label="Mistral Vibe",
        sign_in_command="vibe-acp --setup",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        # A Mistral API key, or a model provider's key of one's own, as a
        # provider of Vibe's config pointed at that model provider.
        login_kinds=("api-key", "model-key"),
        model_key=ModelKeySupport(
            providers=("anthropic", "openai", "amazon-bedrock"),
            model="optional",
            base_url=True,
        ),
        # On a box its Mistral API key is kept in its agents' environment, and
        # a model provider's key is fronted by the gateway, which Vibe's
        # provider is pointed at.
        cloud=CloudSupport(
            login="kept",
            browser_sign_in=False,
            login_kinds=("api-key", "model-key"),
            login_modes=(("model-key", "gateway"),),
            # Mistral's API and the hosts Vibe 3.2.2 reaches with a Mistral
            # key and its sign-in, and the model providers the gateway calls
            # for it. Bedrock's regional hosts are on the `ai-providers` part.
            egress_hosts=(
                "api.mistral.ai",
                "chat.mistral.ai",
                "console.mistral.ai",
                "auth.mistral.ai",
                "api.anthropic.com",
                "api.openai.com",
            ),
            model_providers=("anthropic", "openai", "amazon-bedrock"),
        ),
        tools=(
            ToolSpec(name="bash", description="Executes shell commands"),
            ToolSpec(name="read_file", description="Reads file contents"),
            ToolSpec(name="write_file", description="Creates or overwrites files"),
            ToolSpec(name="edit", description="Makes targeted edits to files"),
            ToolSpec(name="grep", description="Searches file contents"),
            ToolSpec(name="web_fetch", description="Fetches a web page"),
            ToolSpec(name="task", description="Delegates to a subagent"),
            ToolSpec(name="todo", description="Keeps a task list"),
        ),
    ),
    AgentProvider(
        id="goose",
        label="Goose",
        sign_in_command="goose configure",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        login_kinds=("model-key",),
        model_key=ModelKeySupport(
            providers=(
                "anthropic",
                "openai",
                "google",
                "openrouter",
                "amazon-bedrock",
                "xai",
                "groq",
            ),
            model="required",
            base_url=True,
        ),
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=False,
            login_kinds=("model-key",),
            # The gateway holds the person's model provider key, and the CLI
            # gets the gateway as that provider's endpoint and an opaque
            # token. Not Vertex AI (see Pi's). Bedrock's regional hosts are on
            # the same `ai-providers` part.
            egress_hosts=(
                "api.anthropic.com",
                "api.openai.com",
                "generativelanguage.googleapis.com",
                "api.x.ai",
                "openrouter.ai",
                "api.groq.com",
            ),
            model_providers=(
                "anthropic",
                "openai",
                "google",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        connector_type="Goose CLI",
        tools=(
            ToolSpec(name="shell", description="Executes shell commands"),
            ToolSpec(name="write", description="Writes files"),
            ToolSpec(name="edit", description="Edits existing files"),
            ToolSpec(name="delegate", description="Delegates to a subagent"),
        ),
    ),
    AgentProvider(
        id="qwen",
        label="Qwen Code",
        sign_in_command="qwen",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        login_kinds=("model-key",),
        model_key=ModelKeySupport(
            providers=("openai", "anthropic"), model="optional", base_url=True
        ),
        cloud=CloudSupport(
            # Its subscription sign-in (Qwen OAuth for a Plus or Pro plan,
            # through `qwen serve` in the box's controller) is kept in the
            # agents' home, where its CLI renews it itself; a model provider's
            # key is fronted by the gateway. Box only: a machine of the
            # person's own signs in in Qwen itself.
            login="kept",
            browser_sign_in=True,
            login_kinds=("model-key",),
            login_modes=(("model-key", "gateway"),),
            # The gateway holds the person's model provider key, and the CLI
            # gets the gateway as that provider's endpoint and an opaque
            # token. Not Vertex AI (see Pi's). Bedrock's regional hosts are on
            # the same `ai-providers` part. On the kept subscription the
            # agents' CLI calls Qwen itself: its sign-in and renewal host and
            # its API (the hosted egress lists' `provider-qwen`).
            egress_hosts=(
                "api.anthropic.com",
                "api.openai.com",
                "generativelanguage.googleapis.com",
                "api.x.ai",
                "openrouter.ai",
                "api.groq.com",
                "auth.qwen.ai",
                "api.qwen.ai",
            ),
            model_providers=(
                "anthropic",
                "openai",
                "google",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        tools=(
            ToolSpec(name="run_shell_command", description="Executes shell commands"),
            ToolSpec(name="write_file", description="Writes files"),
            ToolSpec(name="edit", description="Edits existing files"),
            ToolSpec(name="read_file", description="Reads file contents"),
            ToolSpec(name="grep_search", description="Searches file contents"),
            ToolSpec(name="glob", description="Finds files by pattern"),
            ToolSpec(name="web_fetch", description="Fetches web pages"),
            ToolSpec(name="agent", description="Delegates a task to a subagent"),
        ),
    ),
    AgentProvider(
        id="droid",
        label="Factory Droid",
        sign_in_command="droid",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        login_kinds=("api-key",),
        connector_type="Droid CLI",
        # On a box, its Factory API key (`FACTORY_API_KEY`), kept in its
        # agents' environment.
        cloud=CloudSupport(
            login="kept",
            browser_sign_in=False,
            login_kinds=("api-key",),
            # Factory's app and API, and the run host droid 1.30.0 marks as
            # required (session sync, organization policy, and model calls
            # for organizations placed there), in the US and the EU.
            egress_hosts=(
                "app.factory.ai",
                "api.factory.ai",
                "prem.factory.ai",
                "app.eu.factory.ai",
                "api.eu.factory.ai",
                "prem.eu.factory.ai",
            ),
        ),
        # Auto mode is Droid's medium autonomy level: edits, installs, builds,
        # tests and git pushes run without asking, by the risk Droid gives each
        # command rather than a review of it.
        new_agent_auto_mode=False,
    ),
    AgentProvider(
        id="cline",
        label="Cline CLI",
        sign_in_command="cline auth",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        # A Cline API key (`CLINE_API_KEY`), or a model provider's key with
        # `CLINE_PROVIDER` and `CLINE_MODEL`, and an Anthropic or OpenAI
        # endpoint in a settings file each launch writes. Cline's own account sign-in has
        # no headless flow, and its terms limit automation: not offered.
        login_kinds=("api-key", "model-key"),
        model_key=ModelKeySupport(
            providers=(
                "anthropic",
                "openai",
                "google",
                "openrouter",
                "amazon-bedrock",
                "xai",
                "groq",
            ),
            model="optional",
            base_url=True,
        ),
        # On a box also a ChatGPT subscription, signed in with Codex's sign-in
        # and renewed by the gateway as Codex's is.
        browser_sign_in=BrowserSignIn(account="ChatGPT", cloud_only=True),
        # On a box its Cline API key is kept in its agents' environment, and
        # a model provider's key and a ChatGPT sign-in are fronted by the
        # gateway, Cline pointed at it by a provider settings file. Not
        # Vertex AI: Claude on Vertex would need the gateway to answer a
        # token exchange.
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=True,
            login_kinds=("api-key", "model-key"),
            login_modes=(("api-key", "kept"),),
            # Cline's API and app, as cline 3.0.76 names them, and the model
            # providers the gateway calls for it.
            egress_hosts=(
                "api.cline.bot",
                "app.cline.bot",
                "api.anthropic.com",
                "api.openai.com",
                "generativelanguage.googleapis.com",
                "api.x.ai",
                "openrouter.ai",
                "api.groq.com",
                "chatgpt.com",
                "auth.openai.com",
            ),
            model_providers=(
                "anthropic",
                "openai",
                "google",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
        ),
        # Its CLI approves every tool or none; nothing reviews a call.
        supports_auto_mode=False,
        tools=(
            ToolSpec(name="run_commands", description="Executes shell commands"),
            ToolSpec(name="read_files", description="Reads file contents"),
            ToolSpec(name="editor", description="Writes and edits files"),
            ToolSpec(name="search_codebase", description="Searches file contents"),
            ToolSpec(name="fetch_web_content", description="Fetches web pages"),
            ToolSpec(name="ask_question", description="Asks the user a question"),
            ToolSpec(name="spawn_agent", description="Delegates to a subagent"),
        ),
    ),
    AgentProvider(
        id="junie",
        steers_mid_turn=True,
        label="Junie",
        sign_in_command="junie",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        login_kinds=("api-key", "model-key"),
        model_key=ModelKeySupport(
            providers=("anthropic", "openai", "google", "openrouter", "xai"),
            model="optional",
            base_url=False,
        ),
        connector_type="Junie CLI",
        # On a box its Junie API key (`JUNIE_API_KEY`) is kept in its agents'
        # environment, and a model provider's key is fronted by the gateway,
        # Junie running on a model profile (or a Bedrock proxy) at it.
        cloud=CloudSupport(
            login="kept",
            browser_sign_in=False,
            login_kinds=("api-key", "model-key"),
            login_modes=(("model-key", "gateway"),),
            model_providers=(
                "anthropic",
                "openai",
                "google",
                "vertex",
                "amazon-bedrock",
                "xai",
                "openrouter",
                "groq",
            ),
            # Junie's own service, its model proxies and JetBrains AI, and
            # the JetBrains account its key is checked against, as Junie
            # 26.12.1's production settings name them.
            egress_hosts=(
                "junie.jetbrains.com",
                "ingrazzio-cloud-prod.labs.jb.gg",
                "ingrazzio-junie-prod.labs.jb.gg",
                "api.jetbrains.ai",
                "api.jetbrains.cloud",
                "account.jetbrains.com",
                "oauth.account.jetbrains.com",
                # The model providers the gateway calls for it.
                "api.anthropic.com",
                "api.openai.com",
                "generativelanguage.googleapis.com",
                "aiplatform.googleapis.com",
                "oauth2.googleapis.com",
                "api.x.ai",
                "openrouter.ai",
                "api.groq.com",
            ),
        ),
        tools=(
            ToolSpec(name="Bash", description="Executes shell commands"),
            ToolSpec(name="Edit", description="Edits existing files"),
            ToolSpec(name="Write", description="Creates new files"),
            ToolSpec(name="Read", description="Reads file contents"),
            ToolSpec(name="Grep", description="Searches file contents"),
            ToolSpec(name="Glob", description="Finds files by pattern"),
            ToolSpec(name="WebSearch", description="Searches the web"),
        ),
    ),
    AgentProvider(
        id="hermes",
        label="Hermes Agent",
        sign_in_command="hermes model",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        connector_type="Hermes CLI",
        # Hermes asks before edits and before the commands its own patterns
        # flag (its `approvals.mode` may have a reviewer judge those), and runs
        # any other command unasked in every mode. No ACP mode changes that,
        # so auto mode has no review to turn on.
        supports_auto_mode=False,
        # A model provider's key, kept in a Hermes profile of the agent's own,
        # so neither the person's own `.env` nor a daemon started on another
        # setup takes its place.
        login_kinds=("model-key",),
        model_key=ModelKeySupport(
            providers=("anthropic", "openai", "amazon-bedrock"),
            model="optional",
            base_url=False,
        ),
        # On a box the gateway holds that key, and the agent's profile names
        # the gateway as the model provider's endpoint.
        cloud=CloudSupport(
            login="gateway",
            browser_sign_in=False,
            login_kinds=("model-key",),
            # The model providers the gateway calls for it. Bedrock's regional
            # hosts are on the same `ai-providers` part.
            egress_hosts=("api.anthropic.com", "api.openai.com"),
            model_providers=("anthropic", "openai", "amazon-bedrock"),
        ),
        tools=(
            ToolSpec(name="terminal", description="Executes shell commands"),
            ToolSpec(name="execute_code", description="Runs code"),
            ToolSpec(name="write_file", description="Writes files"),
            ToolSpec(name="patch", description="Edits existing files"),
            ToolSpec(name="read_file", description="Reads file contents"),
            ToolSpec(name="search_files", description="Searches file contents"),
            ToolSpec(name="web_search", description="Searches the web"),
            ToolSpec(name="web_extract", description="Fetches web pages"),
            ToolSpec(name="delegate_task", description="Delegates to a subagent"),
        ),
    ),
    AgentProvider(
        id="muse",
        label="Muse Code",
        sign_in_command="muse login",
        flag=ADDITIONAL_AGENT_PROVIDERS,
        connector_type="Muse CLI",
        login_kinds=("api-key", "auth-json"),
        browser_sign_in=BrowserSignIn(account="Meta"),
        cloud=CloudSupport(
            login="kept",
            browser_sign_in=True,
            login_kinds=("api-key",),
            login_modes=(("api-key", "gateway"),),
            egress_hosts=("api.meta.ai", "auth.meta.com", "dev.meta.ai"),
        ),
        local_sign_in=True,
        tools=(
            ToolSpec(name="Bash", description="Executes shell commands"),
            ToolSpec(name="Read", description="Reads file contents"),
            ToolSpec(name="Write", description="Creates new files"),
            ToolSpec(name="Edit", description="Edits existing files"),
            ToolSpec(name="Grep", description="Searches file contents"),
            ToolSpec(name="Glob", description="Finds files by pattern"),
            ToolSpec(name="WebSearch", description="Searches the web"),
            ToolSpec(name="Subagent", description="Delegates to a subagent"),
        ),
    ),
)


def agent_providers() -> tuple[AgentProvider, ...]:
    """Every provider, in the order a client offers them."""
    return AGENT_PROVIDERS


def provider_ids() -> list[str]:
    return [provider.id for provider in agent_providers()]


def provider_with_flags(
    provider: AgentProvider, flags: Mapping[str, bool]
) -> AgentProvider:
    """`provider` as a deployment with `flags` shows it: without what its
    `flagged_logins` flag offers where that is off, and its variant where the
    variant's flag is on."""
    provider = _with_flagged_logins(provider, flags)
    variant = provider.variant
    if variant is None or not flags.get(variant.flag, False):
        return provider
    return replace(
        provider,
        label=variant.label,
        sign_in_command=variant.sign_in_command,
        browser_sign_in=(
            replace(provider.browser_sign_in, account=variant.browser_sign_in_account)
            if provider.browser_sign_in is not None
            else None
        ),
        variant=None,
    )


def _with_flagged_logins(
    provider: AgentProvider, flags: Mapping[str, bool]
) -> AgentProvider:
    """`provider` without what `flagged_logins` offers (its flagged login
    kinds and box model logins) where `flags` has that flag off."""
    flag = provider.flagged_logins
    if flag is None or flags.get(flag, False):
        return provider
    kinds = provider.flagged_login_kinds
    cloud = provider.cloud
    return replace(
        provider,
        login_kinds=tuple(k for k in provider.login_kinds if k not in kinds),
        model_key=None if "model-key" in kinds else provider.model_key,
        cloud=(
            None
            if cloud is None
            else replace(
                cloud,
                login_kinds=tuple(
                    k
                    for k in cloud.login_kinds
                    if k not in kinds and k not in cloud.flagged_login_kinds
                ),
                model_providers=(),
            )
        ),
    )


def offered_providers(flags: Mapping[str, bool]) -> tuple[AgentProvider, ...]:
    """The providers whose flag is on in `flags`, in the order a client
    offers them, each as `flags` shows it (`provider_with_flags`)."""
    return tuple(
        provider_with_flags(provider, flags)
        for provider in agent_providers()
        if provider.flag is None or flags[provider.flag]
    )


def offered_provider_ids(flags: Mapping[str, bool]) -> frozenset[str]:
    return frozenset(provider.id for provider in offered_providers(flags))


class ProviderNotOffered(ValueError):
    pass


def require_offered_provider(provider_id: str, flags: Mapping[str, bool]) -> None:
    """Raises UnknownProvider for a provider Switch does not run, and
    ProviderNotOffered, naming its flag, for one this deployment has off."""
    provider = agent_provider(provider_id)
    if provider.flag is not None and not flags[provider.flag]:
        raise ProviderNotOffered(
            f"{provider.label} is not offered on this server: it needs the "
            f"{provider.flag!r} feature flag."
        )


def agent_provider(provider_id: str) -> AgentProvider:
    """The provider named `provider_id`. Raises UnknownProvider, naming the
    providers there are, for one Switch does not run."""
    for provider in agent_providers():
        if provider.id == provider_id:
            return provider
    raise UnknownProvider(
        f"unknown provider {provider_id!r}; one of {', '.join(provider_ids())}"
    )


def new_agent_auto_mode(provider_id: str) -> bool:
    """Whether a new agent on `provider_id` starts in auto mode when its
    creator does not say: never on a provider with no auto mode
    (`supports_auto_mode`), nor on one whose auto mode reviews nothing
    (`new_agent_auto_mode`). Raises UnknownProvider for a provider Switch
    does not run."""
    provider = agent_provider(provider_id)
    return provider.supports_auto_mode and provider.new_agent_auto_mode


def new_agent_auto_approve(provider_id: str, cloud: bool = False) -> bool:
    """Whether a new agent on `provider_id` starts with bypass permissions on
    when its creator does not say (`AgentProvider.new_agent_auto_approve`),
    or, placed on a Switch Cloud machine (`cloud`),
    `AgentProvider.new_agent_auto_approve_on_cloud`. Raises UnknownProvider
    for a provider Switch does not run."""
    provider = agent_provider(provider_id)
    return provider.new_agent_auto_approve or (
        cloud and provider.new_agent_auto_approve_on_cloud
    )


def browser_sign_in_offered(provider_id: str, cloud: bool) -> bool:
    """Whether a machine's controller signs `provider_id` in through a
    browser: on a Switch Cloud box (`cloud`) only where the box does
    (`CloudSupport.browser_sign_in`). Raises UnknownProvider for a provider
    Switch does not run."""
    provider = agent_provider(provider_id)
    if cloud:
        return provider.cloud is not None and provider.cloud.browser_sign_in
    return (
        provider.browser_sign_in is not None and not provider.browser_sign_in.cloud_only
    )


def kept_on_box(provider_id: str) -> bool:
    """Whether a box keeps `provider_id`'s browser sign-in itself, in its
    agents' home, rather than being given it through Switch: a `kept`
    provider a box signs in through a browser that keeps files. A kept
    provider signed in with a given key, typed or from its browser sign-in
    (`browser_sign_in_login`), is withdrawn like any given login. Raises UnknownProvider
    for a provider Switch does not run."""
    provider = agent_provider(provider_id)
    return (
        provider.cloud is not None
        and provider.cloud.login == "kept"
        and provider.cloud.browser_sign_in
        and provider.cloud.browser_sign_in_login is None
    )


def with_new_agent_auto_mode(data: Any) -> Any:
    """A new agent's request body with `auto_mode` filled in from its
    `provider` when the body leaves it out. A body whose provider is missing
    or unknown is returned as it is, for the provider's own validation to
    refuse."""
    if not isinstance(data, dict) or "auto_mode" in data:
        return data
    provider = data.get("provider")
    if not isinstance(provider, str):
        return data
    try:
        default = new_agent_auto_mode(provider)
    except UnknownProvider:
        return data
    return {**data, "auto_mode": default}


def _require_agent_provider(value: str) -> str:
    agent_provider(value)
    return value


AgentProviderId = Annotated[str, AfterValidator(_require_agent_provider)]
"""A provider id in a request body, refused unless the table has it."""
