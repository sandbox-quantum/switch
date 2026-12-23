"""Every event the server may report, and every property each one carries.

This is the privacy boundary, enforced rather than documented: an event or a
property not declared here cannot be sent, and no path forwards an arbitrary
string. :func:`validate` holds two rules — the property set is exact (a
property that does not apply carries an explicit ``none``, so a missing key is
a bug, unless the property is declared :func:`optional`) and values are
closed.

``docs/old/telemetry-events.md`` says why each event exists; this says what is
allowed on the wire.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from switch_core import messaging_platforms
from switch_core.connections.loader import CATALOG as SERVICE_CATALOG
from switch_core.official_templates import official_templates
from switch_core.providers.box_model_logins import BOX_MODEL_PROVIDERS
from switch_core.telemetry.models import MODEL_FAMILIES
from switch_core.telemetry.reactions import REACTIONS, SENTIMENTS

# The wire prefix. One Amplitude project holds several products, so every event
# is namespaced by the one that sent it — the Console sends `switch_console.*`
# against the same relay.
EVENT_NAME_PREFIX = "switch_core"

# Added to every event by the service, not declared by any: who runs the
# deployment (`SwitchConfig.deployment_kind`), so Switch Cloud's traffic can be
# told from the servers people run themselves on any chart. Reserved, so no
# event can declare a property of its own under the name.
DEPLOYMENT_KIND_PROPERTY = "deployment_kind"

# Also added by the service to every event, and reserved the same way. Which
# deployment sent it (its random id, as its own events already carry as their
# device id), so an event reported as a person's can still be broken down by
# server; and which workspace it happened in, when it happened in one, as a
# keyed id only this deployment can make (`Pseudonyms.ref`), so Amplitude can
# count distinct workspaces without the deployment counting them for it.
DEPLOYMENT_REF_PROPERTY = "deployment_ref"
WORKSPACE_REF_PROPERTY = "workspace_ref"


class PropertyType:
    """Base for the three kinds of value a property may take."""

    def check(self, value: object) -> str | None:
        """Return a human-readable reason the value is unacceptable, or None."""
        raise NotImplementedError


@dataclass(frozen=True)
class _Number(PropertyType):
    def check(self, value: object) -> str | None:
        # bool is a subclass of int; a boolean where a count belongs is a
        # mistake worth naming rather than silently recording as 0 or 1.
        if isinstance(value, bool) or not isinstance(value, int | float):
            return f"expected a number, got {type(value).__name__}"
        if value != value or value in (float("inf"), float("-inf")):
            return "expected a finite number"
        return None


@dataclass(frozen=True)
class _Boolean(PropertyType):
    def check(self, value: object) -> str | None:
        if not isinstance(value, bool):
            return f"expected a boolean, got {type(value).__name__}"
        return None


def _outside(allowed: frozenset[str]) -> str:
    """Why a string outside a closed set was refused, without the string.

    The refused value is the one the set exists to keep out of telemetry, and
    `emit_safely` logs this reason, so it must not carry the value itself.
    """
    return f"expected one of {sorted(allowed)}, got a str outside them"


@dataclass(frozen=True)
class _OneOf(PropertyType):
    values: frozenset[str]

    def check(self, value: object) -> str | None:
        if not isinstance(value, str):
            return f"expected one of {sorted(self.values)}, got {type(value).__name__}"
        if value not in self.values:
            return _outside(self.values)
        return None


@dataclass(frozen=True)
class _Ref(PropertyType):
    """A room's or an agent's id. The caller passes the id itself, and the
    service sends only a keyed id made from it (`Pseudonyms.ref`), the same
    on every event the deployment sends and meaningless anywhere else, so
    Amplitude can count distinct rooms or agents without the deployment
    counting them. The id never leaves."""

    kind: str

    def check(self, value: object) -> str | None:
        if not isinstance(value, str) or not value:
            return f"expected a {self.kind} id, got {type(value).__name__}"
        return None


NUMBER = _Number()
BOOLEAN = _Boolean()
ROOM_REF = _Ref("room")
AGENT_REF = _Ref("agent")


def ref_kind(spec: PropertyType) -> str | None:
    """Which kind of id a property carries, if it is a ref (`_Ref`)."""
    kind = spec.kind if isinstance(spec, _Optional) else spec
    return kind.kind if isinstance(kind, _Ref) else None


def one_of(*values: str) -> _OneOf:
    return _OneOf(frozenset(values))


@dataclass(frozen=True)
class _Optional(PropertyType):
    """A property an event leaves out when its value is not known.

    For a number that has no honest stand-in: an age whose timestamp could not
    be read, a room size whose room could not be looked up. A sentinel such as
    -1 is summed and averaged like any other value unless every chart filters
    it, where an absent property is skipped by every aggregation. A caller
    passes None, and the service leaves the key out.
    """

    kind: PropertyType

    def check(self, value: object) -> str | None:
        return self.kind.check(value)


def optional(kind: PropertyType) -> _Optional:
    return _Optional(kind)


class TelemetryCatalogueError(Exception):
    """An event does not match the catalogue.

    Always a programming error rather than a runtime condition: the event name,
    the property names and the set of values a property may take are all fixed
    at author time. Raised rather than logged so it fails in the test that
    builds the event, not in production as a silently malformed record.
    """


# ── Shared value sets ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _RegisteredPlatform(PropertyType):
    """A messaging platform this build registered, or one of `extra`.

    Closed like `one_of`, but the set is read when an event is checked rather
    than written here: it is exactly the adapters registered with the
    collaboration lifecycle, so adding a platform adds its value without an
    edit to this file. Still no free text — a platform key is code, shaped by
    `messaging_platforms.PLATFORM_KEY_PATTERN`, and a value nobody registered
    is refused like any other undeclared value.
    """

    extra: frozenset[str]

    @property
    def values(self) -> frozenset[str]:
        return self.extra | frozenset(messaging_platforms.keys())

    def check(self, value: object) -> str | None:
        allowed = self.values
        if not isinstance(value, str):
            return f"expected one of {sorted(allowed)}, got {type(value).__name__}"
        if value not in allowed:
            return _outside(allowed)
        return None


# Every registered collaboration platform, plus the absence of one. `none`
# rather than omitting the property: see the module docstring on exact property
# sets. `unknown` is a third, distinct case — not "no bridge" but "there is one
# and we could not resolve it" (the lookup itself failed, or its platform is no
# longer registered) — so a transient error is never misreported as an
# internal-only room.
BRIDGE_PLATFORM = _RegisteredPlatform(frozenset({"none", "unknown"}))


# `unknown` as for BRIDGE_PLATFORM: the room exists and the lookup that would
# have named its type failed, which is not the same as it having none.
CHANNEL_TYPE = one_of("channel_public", "channel_private", "direct", "none", "unknown")

# All four connection models in `bridges/agent/protocol/types.py`. Missing one
# drops the registration event for every agent that uses it.
AGENT_TYPE = one_of(
    "always_on", "session_addressable", "session_passive", "auto_session"
)

# The runtimes Switch offers, each as the `known_agent_type` its agents
# declare (`providers/registry.py`, which a test holds this to). Spelled out
# rather than read from the registry, so this file stays the whole list of what
# may be sent.
KNOWN_RUNTIMES = (
    "claude-code",
    "codex",
    "opencode",
    "antigravity",
    "cursor",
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
)

# The runtime behind an agent, from `known_agent_type` in its metadata.
# `other` covers a runtime Switch has no knowledge of; `none` covers an agent
# registered without declaring one at all.
KNOWN_AGENT_TYPE = one_of(*KNOWN_RUNTIMES, "other", "none")

# The runtime as `message_sent` reports it for an agent's message. That event
# looks the sending agent up after the fact, so it has a third answer:
# `unknown`, for a lookup that failed or found no agent.
LOOKED_UP_AGENT_TYPE = one_of(*KNOWN_AGENT_TYPE.values, "unknown")

ACTOR_KIND = one_of("user", "agent", "system")

# Who said a message. `user` is a person on a messaging platform and `member`
# a person in Switch Console; `bot` is an integration posting on a platform (a
# Slack app, a Discord bot or webhook, a Mattermost bot account, another
# Switch server's agent). `platform` is Switch itself speaking — a template's
# kickoff, or a request it carries on a person's behalf — and `unknown` a
# sender whose client could not be looked up.
SENDER_KIND = one_of("user", "member", "bot", "agent", "platform", "unknown")
PREVIOUS_SENDER_KIND = one_of(*SENDER_KIND.values, "none")

# Who joined or left a room through Switch Console.
CONSOLE_MEMBER_KIND = one_of("person", "agent")

OUTCOME = one_of("success", "failure")

# The four built-in types. A user-defined type's slug is free text, so it
# reports as `other` rather than going on the wire.
REFERENCE_TYPE = one_of("google_drive", "confluence", "github", "jira", "other")

# Where a document lives. A room document is scoped to one room and never in
# the library; a library one can be attached to many.
DOCUMENT_SCOPE = one_of("library", "room")

# What a key is for. `agent` authenticates a registered agent, `registration`
# mints new ones, `bootstrap` is the deployment-wide key, `other` is anything
# a later type introduces.
API_KEY_TYPE = one_of("agent", "registration", "bootstrap", "retired", "other")

VISIBILITY = one_of("private", "public")

# What a template provisions. Free text in the schema; these are the three the
# product itself uses, and anything an operator invents reports as `other`.
TEMPLATE_KIND = one_of("room", "group", "agent", "other")

# Shared by the connect and disconnect events: one classifier feeds both, so a
# value only one of them declares fails validation when a bridge drops.
BRIDGE_FAILURE_REASON = one_of(
    "none", "auth_failed", "network", "platform_error", "config_invalid", "unknown"
)

# A yes/no fact the server sometimes cannot establish — a failed lookup reports
# `unknown` rather than collapsing "could not tell" into `false`, a value the
# code has no evidence for. Not BOOLEAN: a property that can be unknown is a
# three-valued fact, not a boolean with a spare bit smuggled into it.
TRISTATE = one_of("true", "false", "unknown")

# The team survey's choices as they go on the wire (`gateway/team_survey.py`
# maps each choice to one, and a test holds every choice to having one).
TEAM_SURVEY_COMPANY_SIZES = ("1_10", "11_50", "51_200", "201_1000", "1000_plus")
TEAM_SURVEY_ROLES = (
    "ai_ml_engineer",
    "platform_devops",
    "engineering_leader",
    "security_compliance",
    "other",
)
TEAM_SURVEY_USE_CASES = (
    "coding_agents",
    "agents_in_chat",
    "automating_workflows",
    "support_triage",
    "internal_tools",
    "other",
)


# A workspace role: `admin` or `member`, as `tenant_members.role` holds them.
WORKSPACE_ROLE = one_of("admin", "member")

# Where an agent runs for Switch: on a device of its owner's that Switch
# manages it on (`agent_controllers.kind`: Switch Console's own, a headless
# controller, or a Switch Cloud machine), `none` for an agent no device runs
# for Switch (registered by hand, or a subagent), and `unknown` for one whose
# device could not be looked up.
PLACEMENT = one_of("console", "daemon", "ec2", "none", "unknown")


@dataclass(frozen=True)
class _Registered(PropertyType):
    """One of a set of slugs code registers, or one of `extra`: closed like
    `one_of`, with the set read from where it is registered rather than
    listed here, as `_RegisteredPlatform` reads the platforms. Adding an
    official template or a service connection then needs no edit here."""

    registered: frozenset[str]
    extra: frozenset[str]

    @property
    def values(self) -> frozenset[str]:
        return self.registered | self.extra

    def check(self, value: object) -> str | None:
        if not isinstance(value, str):
            return f"expected a registered slug, got {type(value).__name__}"
        if value not in self.values:
            return _outside(self.values)
        return None


# Every official template, by its slug, and `switch-expert`, which the server
# no longer serves but Switch Console still runs against an older server;
# `saved` for a template a person or agent saved; `custom` for a document run
# without being saved; `none` for no template at all. A saved template's name
# is free text, and never goes on the wire.
TEMPLATE = _Registered(
    registered=frozenset(
        template.id.removeprefix("official:") for template in official_templates()
    ),
    extra=frozenset({"switch-expert", "saved", "custom", "none"}),
)

# A service connection (`connections/catalog`), by its slug: code, not text.
SERVICE = _Registered(registered=frozenset(SERVICE_CATALOG), extra=frozenset({"other"}))

# The provider ids Switch runs agents with (`providers/registry.py`).
PROVIDER = one_of(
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
    "other",
)

# A model provider a box model login is for (`providers/box_model_logins.py`).
MODEL_PROVIDER = one_of(*BOX_MODEL_PROVIDERS)

# What a sign-up's address says about who signed up: a domain an organisation
# controls (`work`), a public mail provider's (`free`), a throwaway one
# (`disposable`), or no address to read (`unknown`). From the vendored lists
# in `gateway/email_domain_lists`.
EMAIL_KIND = one_of("work", "free", "disposable", "unknown")
# Where an agent came from (`telemetry/origins.py`): switch-buddy, another
# template that comes with Switch, or anything else (made by hand, by an agent,
# or from a saved template). Read from the server's own record of the template
# run, never from a name. `unknown` when that record could not be read.
AGENT_ORIGIN = one_of("buddy", "official_template", "other", "unknown")

# How often a room schedule posts: once at a set moment, or on a cron rule.
SCHEDULE_KIND = one_of("once", "recurring")

# The family of model a turn ran (`telemetry/models.py`), never its id.
MODEL_FAMILY = one_of(*MODEL_FAMILIES)

# How someone came to Switch: the team survey's "How did you hear about
# Switch?" (`gateway/team_survey.py`) and the source a sign-up link carried
# (`utm_source`, read into these by the web dashboard), `none` for neither.
HEARD_FROM = one_of(
    "search",
    "social_media",
    "colleague",
    "github",
    "marketplace",
    "event",
    "newsletter_blog",
    "ai_assistant",
    "other",
    "none",
)

# A milestone on a person's way in, reported once for each person
# (`person_milestone`).
PERSON_MILESTONE = one_of(
    "provider_connected",
    "first_buddy_reply",
    "own_agent_created",
    "own_agent_used",
    "first_room",
    "messaging_app_connected",
    "first_teammate_post",
)

# How a person reached a milestone: switch-buddy did it or led them there, a
# template made it, or they did it themselves (the Agents tab, a room made by
# hand); `none` where the question does not apply or cannot be told.
MILESTONE_ROUTE = one_of("buddy", "template", "manual", "none")

# Which decision backend a workspace's auto-route used: the server's own
# decision service as its default, the workspace's own endpoint, or a choice
# that service runs (Haiku, its self-hosted model, Gemini).
DECISION_BACKEND = one_of(
    "server_default",
    "endpoint",
    "haiku_anthropic",
    "haiku_bedrock",
    "self_hosted",
    "gemini",
)

# The confidence the decision service gave its choice, in tenths above one
# half, where a threshold sits; `none` when it gave none.
DECISION_CONFIDENCE = one_of(
    "none", "lt_0.5", "0.5_0.6", "0.6_0.7", "0.7_0.8", "0.8_0.9", "0.9_1.0"
)

# Whether the server's decision service needed its fallback model for an
# answer, and which answered: the default before the fallback started
# (`not_needed`), the fallback first (`won`), the default after the fallback
# started (`lost`), or the fallback once the default failed
# (`primary_failed`). `none` when no fallback is configured; `unknown` for a
# workspace's own endpoint or a service that does not say; `other` for an
# outcome this release does not know.
DECISION_FALLBACK = one_of(
    "not_needed", "won", "lost", "primary_failed", "none", "unknown", "other"
)

# Why a decision service gave no usable answer: no answer in time, no
# connection, an answer other than 200, an answer that was not a decision (or
# named an agent that was not a candidate), a workspace key the server can no
# longer decrypt, or a workspace endpoint the server's outbound policy refuses.
DECISION_FAILURE_REASON = one_of(
    "timeout",
    "unreachable",
    "error_status",
    "bad_answer",
    "key_unreadable",
    "endpoint_refused",
)


# ── The catalogue ────────────────────────────────────────────────────────────

# Every milestone answers "how long after install did this first happen", so
# they share a property and differ only in what else they carry.
_SINCE_INSTALL: Mapping[str, PropertyType] = {"seconds_since_install": NUMBER}


CATALOGUE: Mapping[str, Mapping[str, PropertyType]] = {
    # ── Accounts, workspaces and cloud machines ─────────────────────────────
    # Switch Cloud's funnel, though any server that has them sends them:
    # `deployment_kind`, on every event, says which kind of server it was.
    "account_created": {
        "method": one_of("signup", "oidc", "authkit", "admin"),
        "email_kind": EMAIL_KIND,
        # The person had an invitation waiting for their address when the
        # account was made: a sign-up an existing member drove.
        "with_invitation": BOOLEAN,
        # Where the sign-up link came from (`utm_source`, read by the web
        # dashboard into `HEARD_FROM`); `none` for none, and for single sign-on.
        "referral": HEARD_FROM,
    },
    # A person leaving Switch: their account deleted, by themselves.
    # `workspace_count` is how many workspaces they were in.
    "account_deleted": {
        "age_days": optional(NUMBER),
        "workspace_count": NUMBER,
    },
    # A person signing in: with a password, through single sign-on (in the
    # browser, or Switch Console's window), or by a link Switch Console made
    # to open the dashboard signed in. Who, by their pseudonym; the count of
    # these per person is how often they come back.
    "signed_in": {"method": one_of("password", "oidc", "authkit", "console_link")},
    # The "Tell us about your team" answers, each time a person gives them, as
    # slugs of the survey's closed choices (`gateway/team_survey.py`).
    "team_survey_answered": {
        "company_size": one_of(*TEAM_SURVEY_COMPANY_SIZES),
        "role": one_of(*TEAM_SURVEY_ROLES),
        **{f"use_{use_case}": BOOLEAN for use_case in TEAM_SURVEY_USE_CASES},
        # "How did you hear about Switch?"; `none` when they left it.
        "heard_from": HEARD_FROM,
    },
    "signup_refused": {
        "reason": one_of("disabled", "rate_limited", "email_taken", "country")
    },
    "workspace_created": {
        "new_organization": BOOLEAN,
        # The person's first workspace: they belonged to none before it.
        "is_first_workspace": BOOLEAN,
    },
    # A person joining a workspace, as theirs, however they came in: an
    # invitation addressed to them (`invitation`) or a link (`invite_link`),
    # their e-mail domain (`domain`), an organization admin adding them
    # (`admin_added`), making it (`created`), or signing up into the
    # deployment's own workspace (`default_workspace`). One per join; a person
    # already in it is not joining it.
    "workspace_member_joined": {
        "via": one_of(
            "invitation",
            "invite_link",
            "domain",
            "admin_added",
            "created",
            "default_workspace",
            "organization",
        ),
        "role": WORKSPACE_ROLE,
    },
    # Someone taken out of a workspace: leaving it themselves (`self`), or
    # removed by an admin (`admin`).
    "workspace_member_removed": {"removed_by": one_of("self", "admin", "directory")},
    "workspace_deleted": {
        "age_days": optional(NUMBER),
        "member_count": NUMBER,
    },
    # One per claim that changed something, naming the first of these that
    # applies: a retained machine joined from another workspace is
    # `joined_workspace`, though the claim runs it again as well.
    "cloud_machine_requested": {
        "change": one_of("new", "joined_workspace", "unretained", "restarted"),
    },
    # `provisioning_seconds` is from the claim to the first controller report,
    # for a new machine; left out for a later start, which nothing times.
    # Reported as the machine's owner's from here down, whoever's request or
    # which of Switch's own passes noticed. `backend` is a VM (hosted agents
    # v1) or a box.
    "cloud_machine_ready": {
        "new_machine": BOOLEAN,
        "provisioning_seconds": optional(NUMBER),
        "backend": one_of("vm", "box"),
    },
    "cloud_machine_failed": {
        "backend": one_of("vm", "box"),
        "reason": one_of(
            "not_scheduled",
            "never_started",
            "never_connected",
            "owner_left",
            "needs_attention",
            "reported",
        ),
    },
    # A person's starts and stops apart from Switch's own, so the two can be
    # told apart by name: Switch waking a machine it put to sleep because its
    # agent was addressed or placed, and putting it to sleep when idle, are
    # not anyone using it. `returned` is Switch waking it because its owner
    # came back to an app, `provider_setup` because they signed a provider in
    # or checked one.
    "cloud_machine_woken": {
        "trigger": one_of("message", "agent_placed", "returned", "provider_setup")
    },
    "cloud_machine_idle_stopped": {},
    "cloud_machine_started": {"stopped_by": one_of("idle", "owner", "unknown")},
    "cloud_machine_stopped": {},
    # ── Milestones ───────────────────────────────────────────────────────────
    # At most once per deployment, and only for one installed after this
    # shipped. Together they are the activation funnel.
    "deployment_installed": dict(_SINCE_INSTALL),
    # The first connector a person added. One the setup step registered itself
    # never claims it, or a bundled connector would, seconds after install.
    "first_connector_added": {**_SINCE_INSTALL, "bridge_platform": BRIDGE_PLATFORM},
    "first_room_created": {
        **_SINCE_INSTALL,
        "channel_type": CHANNEL_TYPE,
        "bridge_platform": BRIDGE_PLATFORM,
    },
    "first_room_active": {
        **_SINCE_INSTALL,
        "bridge_platform": BRIDGE_PLATFORM,
        "seconds_since_room_created": NUMBER,
    },
    "first_agent_registered": {
        **_SINCE_INSTALL,
        "known_agent_type": KNOWN_AGENT_TYPE,
    },
    # An agent's first live connection. Released servers sent the same moment
    # as `first_session_started`, which is no longer sent; on a deployment that
    # sent it, this is claimed in its place (`SUPERSEDED_MILESTONES`).
    "first_agent_connected": {**_SINCE_INSTALL, "known_agent_type": KNOWN_AGENT_TYPE},
    # The first coding-agent session a host reported (`session_started`): an
    # agent doing work, not just coming online. A deployment that had already
    # done either before this existed claims it without reporting, so it never
    # announces a "first" months in (`settle_superseded_milestones`).
    "first_agent_session": {
        **_SINCE_INSTALL,
        "known_agent_type": KNOWN_AGENT_TYPE,
        "start_source": one_of("user", "room", "automation", "unknown"),
    },
    # ── Lifecycle ────────────────────────────────────────────────────────────
    # The version is a resource attribute, so this is the upgrade curve. Once
    # per process start, so once per replica: count deployments as distinct
    # `deployment_ref`, not events.
    "deployment_started": {},
    "room_created": {
        # Which room, as a keyed id (`ROOM_REF`).
        "room_ref": ROOM_REF,
        # The template it was made from, when it was.
        "template": TEMPLATE,
        "channel_type": CHANNEL_TYPE,
        "bridge_platform": BRIDGE_PLATFORM,
        "agent_count": NUMBER,
        "human_count": NUMBER,
        "has_instructions": BOOLEAN,
        "created_by_kind": ACTOR_KIND,
        "from_template": BOOLEAN,
        "console_chat": BOOLEAN,
        # Made by a switch-buddy (`created_by_kind` is then `agent`).
        "created_by_buddy": BOOLEAN,
    },
    "room_became_active": {
        # Which room, as a keyed id (`ROOM_REF`).
        "room_ref": ROOM_REF,
        "seconds_since_room_created": NUMBER,
        "bridge_platform": BRIDGE_PLATFORM,
        "channel_type": CHANNEL_TYPE,
        "agent_count": NUMBER,
        "created_by_kind": ACTOR_KIND,
        "console_chat": BOOLEAN,
    },
    "room_archived": {
        # Which room, as a keyed id (`ROOM_REF`).
        "room_ref": ROOM_REF,
        "bridge_platform": BRIDGE_PLATFORM,
        "age_days": optional(NUMBER),
        "was_ever_active": TRISTATE,
        "console_chat": BOOLEAN,
    },
    "room_agents_added": {"agent_count": NUMBER, "added_by_kind": ACTOR_KIND},
    "room_agents_removed": {"agent_count": NUMBER, "removed_by_kind": ACTOR_KIND},
    # ── Removals ─────────────────────────────────────────────────────────────
    # Counts fall for several reasons and only these say which. Each carries
    # the lifespan: deleted after an hour and after a year mean opposite things.
    "room_deleted": {
        # Which room, as a keyed id (`ROOM_REF`).
        "room_ref": ROOM_REF,
        "bridge_platform": BRIDGE_PLATFORM,
        "channel_type": CHANNEL_TYPE,
        "created_by_kind": ACTOR_KIND,
        "age_days": optional(NUMBER),
        "was_ever_active": TRISTATE,
        "agent_count": NUMBER,
        "console_chat": BOOLEAN,
    },
    "agent_deleted": {
        # Which agent, as a keyed id (`AGENT_REF`).
        "agent_ref": AGENT_REF,
        "known_agent_type": KNOWN_AGENT_TYPE,
        "age_days": optional(NUMBER),
        "room_count": NUMBER,
        "had_parent": BOOLEAN,
    },
    "connector_removed": {
        "bridge_platform": BRIDGE_PLATFORM,
        "age_days": optional(NUMBER),
        # Removed having never connected is a failed setup; removed after
        # months is a decision. `unknown` when the durable record itself
        # could not be read — that is not evidence either way, and reporting
        # it as `false` would misfile a lookup failure as a failed setup.
        "was_ever_connected": TRISTATE,
        "room_count": NUMBER,
    },
    "agent_registered": {
        # Which agent, as a keyed id (`AGENT_REF`).
        "agent_ref": AGENT_REF,
        "agent_type": AGENT_TYPE,
        "known_agent_type": KNOWN_AGENT_TYPE,
        # `gateway` is Console *and* the browser dashboard: they authenticate
        # identically, so the server cannot tell them apart.
        # `managed` is an agent Switch runs on one of its owner's devices,
        # made through agent management in Console, on the web or by an agent.
        "registration_path": one_of(
            "bootstrap", "personal_key", "gateway", "managed", "other"
        ),
        "has_parent": BOOLEAN,
        "placement": PLACEMENT,
        # Made by a switch-buddy acting for its owner (`create_agent`), as
        # against by a person or another agent: the "Buddy built their first
        # agent" step, without an event of its own.
        "created_by_buddy": BOOLEAN,
        # Made by a template run (`run_template`, or a template in Switch
        # Console or the dashboard). With `created_by_buddy`, the route an
        # agent came by: switch-buddy, a template, or by hand.
        "from_template": BOOLEAN,
    },
    # A managed agent management would not create, by its reason code: a
    # machine offline or revoked, a provider not installed or not signed in,
    # no room on the machine. `other` for any code not listed. Where people
    # stall between deciding on an agent and having one.
    "agent_create_refused": {
        "reason": one_of(
            "controller_offline",
            "controller_revoked",
            "provider_not_installed",
            "provider_version_unsupported",
            "provider_login_missing",
            "provider_login_expired",
            "capacity_exceeded",
            "machine_starting",
            "not_found",
            "validation_error",
            "definition_invalid",
            "forbidden",
            "workspace_archived",
            "account_suspended",
            "other",
        ),
        "from_template": BOOLEAN,
        "by_buddy": BOOLEAN,
    },
    # An agent posting for the first time, once per agent: the time from its
    # creation to its first answer. Filtered on `created_by_buddy`, the
    # time-to-value of switch-buddy's first agent. Per agent rather than a
    # once-per-deployment milestone, so it counts on Switch Cloud too.
    "agent_first_reply": {
        "seconds_since_agent_created": NUMBER,
        "agent_origin": AGENT_ORIGIN,
        "created_by_buddy": BOOLEAN,
        "from_template": BOOLEAN,
        # Its owner's first agent other than a switch-buddy, decided here
        # since events carry no owner: the first own agent's first answer.
        "owners_first_agent": BOOLEAN,
        # Time from the owner's account being created (about first sign-in)
        # and from their switch-buddy being created (about onboarding
        # starting); left out when it cannot be told.
        "seconds_since_owner_joined": optional(NUMBER),
        "seconds_since_buddy_created": optional(NUMBER),
    },
    # A turn an agent was asked to act on that ended without it posting, so
    # its session host posted "I finished without replying." for it:
    # `completed` when the turn ran to its end, `failed` when it failed.
    # Recognised by the host's fixed wording; nothing of it is sent.
    "agent_turn_unanswered": {
        "outcome": one_of("completed", "failed"),
        "agent_origin": AGENT_ORIGIN,
    },
    # An agent coming online: its first live connection. No "start source": the
    # server sees an authenticated connection whether a person launched the
    # session or Console spawned it. `session_started` is the one that says.
    # Released servers sent it as `agent_session_started`.
    "agent_connected": {"known_agent_type": KNOWN_AGENT_TYPE, "placement": PLACEMENT},
    # A coding-agent session starting, as its host reports it once, when the
    # session is new. `start_source` is what the launcher stamped on it: `user`
    # a person starting one in Console, `room` the agent being addressed in a
    # room, `automation` Console's local automation API, and `unknown` a
    # launcher that said nothing — reported rather than dropped, so a launch
    # path nobody stamped shows up as a gap instead of as no sessions.
    "session_started": {
        # Which agent, as a keyed id (`AGENT_REF`).
        "agent_ref": AGENT_REF,
        "start_source": one_of("user", "room", "automation", "unknown"),
        "known_agent_type": KNOWN_AGENT_TYPE,
        "placement": PLACEMENT,
        "agent_origin": AGENT_ORIGIN,
    },
    # No runtime: the connection registry is the only thing that knows a
    # session ended and it holds none. Starts carry it. Dated to the last
    # connection closing, not to the end of the grace that confirmed it.
    # Released servers sent it as `agent_session_ended`.
    "agent_disconnected": {
        "duration_seconds": NUMBER,
        "reason": one_of(
            "normal", "heartbeat_lapsed", "replaced", "room_claimed", "error"
        ),
    },
    "connector_added": {
        "bridge_platform": BRIDGE_PLATFORM,
        # Left out where the deployment has no install clock.
        "seconds_since_install": optional(NUMBER),
        "seconds_since_configured": optional(NUMBER),
        # Registered by the deployment's setup step (a bundled connector)
        # rather than by a person. Filter these out to measure onboarding.
        "is_preconfigured": BOOLEAN,
        # The first connector a person added: never true for a preconfigured
        # one, and a preconfigured one already running does not make it false.
        "is_first_connector": BOOLEAN,
        "failed_attempts_before_success": NUMBER,
        # How the messaging app was connected: through the official app's
        # install link, with an app of the workspace's own, or by the
        # deployment's setup step; `unknown` when that could not be read.
        "connection_kind": one_of(
            "official_app", "own_app", "preconfigured", "unknown"
        ),
    },
    "bridge_connected": {
        # Which side of the bridge: always "collaboration" today; "agent" is
        # declared so the agent bridge can report the same events.
        "bridge": one_of("collaboration", "agent"),
        "bridge_platform": BRIDGE_PLATFORM,
        "outcome": OUTCOME,
        # `none` on success, so the property set stays exact either way.
        "failure_reason": BRIDGE_FAILURE_REASON,
        # How long the attempt took. Nothing else times this: connecting a
        # bridge is a background task rather than a request the server serves,
        # so it is invisible to `switch.http.request.duration`, and a connect
        # that succeeds after ninety seconds and one that succeeds in two are
        # otherwise the same row. Measured on a monotonic clock, in whole
        # milliseconds, on both outcomes — a failure's latency is the more
        # interesting of the two, because a timeout and a refusal look identical
        # in the failure code and nothing alike in the time.
        "duration_ms": optional(NUMBER),
    },
    # ── Messages ─────────────────────────────────────────────────────────────
    # One per message, unlike everything above. They carry no identifier, so
    # they answer "how much, and between whom", never "who": distinct people
    # come from the period counts and the snapshot. A multi-file post is one
    # message, not one per file.
    #
    # Everything a participant chose to say in a room, on a messaging
    # platform or in Switch Console — the population the tenant is metered
    # for. Notices Switch posts on someone's behalf are not in it.
    # `known_agent_type` is the sending agent's runtime, carried only when an
    # agent said it. The room sizes are its members right now, so averaging
    # them over these events gives the room size a typical message is said to;
    # `room_user_count` separates an agent answering people from agents
    # talking among themselves. A room that could not be read leaves its
    # sizes out.
    "message_sent": {
        # Which room, as a keyed id: `PROPCOUNT` over it is active rooms, for
        # any date range (`ROOM_REF`).
        "room_ref": ROOM_REF,
        # Which agent, when an agent said it (`AGENT_REF`).
        "agent_ref": optional(AGENT_REF),
        # Who spoke last in the room before this, as this process saw it in
        # the last day (`none` when it saw nothing): a person's message after
        # an agent's, or an agent's after a person's, is a turn.
        "previous_sender_kind": PREVIOUS_SENDER_KIND,
        "sender_kind": SENDER_KIND,
        "known_agent_type": optional(LOOKED_UP_AGENT_TYPE),
        # Only when an agent said it, as `known_agent_type`.
        "agent_origin": optional(AGENT_ORIGIN),
        "bridge_platform": BRIDGE_PLATFORM,
        "channel_type": CHANNEL_TYPE,
        "console_chat": TRISTATE,
        "room_user_count": optional(NUMBER),
        "room_agent_count": optional(NUMBER),
        "has_attachment": BOOLEAN,
        "in_thread": BOOLEAN,
        # Whether a switch-buddy is in the room.
        "buddy_in_room": TRISTATE,
        # On an agent's message: seconds since the person's message it is the
        # first answer to, in that room, when this process saw one in the last
        # hour. On a person's message: seconds since the last agent message
        # there, in the last day. Left out otherwise.
        "seconds_since_person_message": optional(NUMBER),
        "seconds_since_agent_reply": optional(NUMBER),
    },
    # A message an agent was asked to act on: addressed to it and let through
    # its addressing policy and budget, whether or not the agent was there to
    # take it. One per agent addressed, so a message naming two agents is two
    # of these and one `message_sent`; a multi-file post delivered in two
    # pieces is not counted again. `agent_live` is whether the agent had a live
    # session for the room when it arrived: false for one that was offline or
    # still starting, and always for a session_passive agent, which reads its
    # messages later rather than live.
    "agent_message_received": {
        # Which room and which agent, as keyed ids (`ROOM_REF`, `AGENT_REF`):
        # distinct agents asked something is active agents. The agent's is
        # left out when it could not be looked up.
        "room_ref": ROOM_REF,
        "agent_ref": optional(AGENT_REF),
        "sender_kind": SENDER_KIND,
        "known_agent_type": KNOWN_AGENT_TYPE,
        "agent_origin": AGENT_ORIGIN,
        "bridge_platform": BRIDGE_PLATFORM,
        "channel_type": CHANNEL_TYPE,
        "console_chat": TRISTATE,
        "has_attachment": BOOLEAN,
        "agent_live": BOOLEAN,
        # Whether the person asking owns the agent: their own agent used.
        "from_owner": TRISTATE,
    },
    # ── Switch Console chats ─────────────────────────────────────────────────
    # What people do to their chats in Switch Console, reported by the chat
    # service once committed. A chat being made is `room_created` with
    # `console_chat`. Console manages any room a person is in, not only the
    # chats it made, so the membership and list events say which.
    #
    # A direct chat turned group, for good: by a second person or a second
    # agent joining it.
    "console_chat_became_group": {
        "trigger": one_of("person_added", "agent_added"),
        "age_days": optional(NUMBER),
    },
    # Someone added to a room from Console by one of its managers; already in
    # is not an add. A person added is also a `room_users_added`, which counts
    # adds from everywhere; this one says it was Console. `channel_type` is the room's after the add, so a direct
    # chat that this made a group reads `channel_private`.
    "console_member_added": {
        "member_kind": CONSOLE_MEMBER_KIND,
        "channel_type": CHANNEL_TYPE,
        "console_chat": BOOLEAN,
    },
    # Someone taken out of a room from Console. `left` is a person taking
    # themselves out, as against a manager removing them; always false for an
    # agent.
    "console_member_removed": {
        "member_kind": CONSOLE_MEMBER_KIND,
        "left": BOOLEAN,
        "channel_type": CHANNEL_TYPE,
        "console_chat": BOOLEAN,
    },
    # A person taking a room off their own Console list, and putting it back.
    # Only a change is reported: hiding a hidden room is not, and nor is a
    # room coming back on its own because something new was said in it.
    "console_room_hidden": {
        "channel_type": CHANNEL_TYPE,
        "age_days": optional(NUMBER),
        "console_chat": BOOLEAN,
    },
    "console_room_shown": {
        "channel_type": CHANNEL_TYPE,
        "age_days": optional(NUMBER),
        "console_chat": BOOLEAN,
    },
    # ── switch-buddy ─────────────────────────────────────────────────────────
    # Each person's own assistant, and the way into Switch for a new person
    # (`telemetry/buddies.py`). Reported as its owner's, whoever's request or
    # agent caused them, so meeting it, talking to it and what it then does
    # for them are one person's funnel.
    #
    # A buddy made from the switch-buddy template, by a person in Console or
    # on the web, or by an agent running the template for them.
    "buddy_created": {
        "known_agent_type": KNOWN_AGENT_TYPE,
        "created_by_kind": ACTOR_KIND,
        "placement": PLACEMENT,
    },
    # A person's message in a room their buddy is in: what they asked it.
    "buddy_message_sent": {
        "sender_kind": SENDER_KIND,
        "bridge_platform": BRIDGE_PLATFORM,
        "channel_type": CHANNEL_TYPE,
        "console_chat": TRISTATE,
        "has_attachment": BOOLEAN,
    },
    # The buddy saying something. `seconds_since_person_message` is from the
    # last person's message in that room this process saw, when it saw one in
    # the last hour: how long a person waited for an answer.
    "buddy_replied": {
        "bridge_platform": BRIDGE_PLATFORM,
        "channel_type": CHANNEL_TYPE,
        "console_chat": TRISTATE,
        "seconds_since_person_message": optional(NUMBER),
    },
    # ── Agent turns, controls and approvals ─────────────────────────────────
    # One per turn an agent's session finished, as its host reported it
    # (`session_activity/service.py`), as the agent's owner's. `outcome`:
    # `replied` (it posted in the room), `no_reply` (it ended without posting,
    # and Switch said so for it), `interrupted`, `error`. `seconds_since_asked`
    # is from the message that started the turn to its end; `steered_count`
    # the messages delivered into the running turn, and `queued_count` 1 when
    # the message that started it waited for an earlier turn to end, so its
    # sum is the messages that waited.
    "turn_ended": {
        # Which agent, as a keyed id (`AGENT_REF`).
        "agent_ref": AGENT_REF,
        "known_agent_type": KNOWN_AGENT_TYPE,
        "agent_origin": AGENT_ORIGIN,
        "placement": PLACEMENT,
        "model_family": MODEL_FAMILY,
        "outcome": one_of("replied", "no_reply", "interrupted", "error"),
        "error_kind": one_of(
            "none",
            "rate_limited",
            "auth",
            "overloaded",
            "too_large",
            "network",
            "other",
        ),
        "seconds_since_asked": optional(NUMBER),
        "steered_count": NUMBER,
        "queued_count": NUMBER,
    },
    # A person resetting, compacting, interrupting or retrying an agent's
    # session from a room or a Switch Console chat (`!reset`, the Stop button).
    # `all_agents` is the every-agent form (`!reset-all-agents`).
    "session_control": {
        "action": one_of("reset", "compact", "interrupt", "retry"),
        "via": one_of("room", "console_chat"),
        "all_agents": BOOLEAN,
    },
    # A permission request or a question an agent's session put to a person,
    # and how it was answered. `decision` is the option chosen for an
    # approval, `answered` for questions, `expired` when nobody answered in
    # time and `closed` when the session took it back. `answered_via` is
    # where: a room's card, a Switch Console chat, the web, Switch Console's
    # session view, or `none` for no one.
    "approval_requested": {
        "kind": one_of("approval", "questions"),
        "known_agent_type": KNOWN_AGENT_TYPE,
        "agent_origin": AGENT_ORIGIN,
        "model_family": MODEL_FAMILY,
        "in_room": BOOLEAN,
    },
    "approval_answered": {
        "kind": one_of("approval", "questions"),
        "decision": one_of(
            "accept",
            "accept_for_session",
            "decline",
            "cancel",
            "answered",
            "expired",
            "closed",
        ),
        "answered_via": one_of(
            "room", "console_chat", "web", "console_session", "none"
        ),
        "known_agent_type": KNOWN_AGENT_TYPE,
        "model_family": MODEL_FAMILY,
        "seconds_to_answer": optional(NUMBER),
    },
    # A device's login for an AI provider changing state, as the device
    # reported it, as its owner's: `missing` or `expired` is a provider
    # failure a person has to fix.
    "provider_login_changed": {
        "provider": PROVIDER,
        "auth": one_of("ok", "missing", "expired", "unconfirmed", "unknown"),
        "placement": PLACEMENT,
    },
    # A reaction added to or taken off a message on a messaging app. The
    # reaction by its name in `telemetry/reactions.py` (`custom` for a
    # workspace's own emoji, `other` for one not listed), what it usually
    # means, and whose message it was on. As the person who reacted, when
    # their chat account is linked.
    "message_reaction": {
        "bridge_platform": BRIDGE_PLATFORM,
        "reaction": one_of(*REACTIONS),
        "sentiment": one_of(*SENTIMENTS),
        "change": one_of("added", "removed"),
        "on": one_of("agent", "person", "bot", "unknown"),
        "agent_origin": optional(AGENT_ORIGIN),
    },
    # ── People's way in ─────────────────────────────────────────────────────
    # Once per person per milestone, as that person's: how they got there and
    # how long after their account was made. `first_teammate_post` is the
    # first post in a workspace by someone other than whoever made it,
    # reported as theirs.
    "person_milestone": {
        "milestone": PERSON_MILESTONE,
        "route": MILESTONE_ROUTE,
        "seconds_since_signup": optional(NUMBER),
    },
    # ── Decision routing ─────────────────────────────────────────────────────
    # One per message auto-route asked a decision service about. Which agent,
    # room or message is never said: only whether an agent was picked, how
    # sure the service was, how long it took and which kind of backend
    # answered. `latency_ms` is measured by Switch, around the whole request.
    "decision_made": {
        "backend": DECISION_BACKEND,
        "outcome": one_of("agent", "none"),
        "confidence": DECISION_CONFIDENCE,
        "latency_ms": NUMBER,
        "fallback": DECISION_FALLBACK,
    },
    # A decision service that gave no usable answer, so the message went to
    # nobody, or to the room's triage agent.
    "decision_failed": {
        "backend": DECISION_BACKEND,
        "reason": DECISION_FAILURE_REASON,
    },
    # ── Resources, keys and groups ───────────────────────────────────────────
    # Creating is intent, attaching is use, and the gap between them is the
    # signal — hence both.
    "reference_created": {
        "reference_type": REFERENCE_TYPE,
        "read_visibility": VISIBILITY,
        "created_by_kind": ACTOR_KIND,
    },
    "reference_attached_to_room": {"reference_type": REFERENCE_TYPE},
    "reference_deleted": {
        "reference_type": REFERENCE_TYPE,
        "age_days": optional(NUMBER),
    },
    "document_created": {
        "scope": DOCUMENT_SCOPE,
        "created_by_kind": ACTOR_KIND,
        "has_instructions": BOOLEAN,
    },
    "document_attached_to_room": {},
    "document_deleted": {"scope": DOCUMENT_SCOPE, "age_days": optional(NUMBER)},
    # No `created_by_kind`: only a person can make one.
    "package_created": {},
    "package_attached_to_room": {"reference_count": NUMBER, "document_count": NUMBER},
    "package_deleted": {"age_days": optional(NUMBER)},
    "api_key_created": {"key_type": API_KEY_TYPE},
    "api_key_revoked": {"key_type": API_KEY_TYPE, "age_days": optional(NUMBER)},
    "room_group_created": {"has_parent": BOOLEAN},
    "room_group_deleted": {"room_count": NUMBER, "age_days": optional(NUMBER)},
    # The schema, not an instance: registering one extends what Switch can
    # point at.
    "reference_type_created": {},
    "reference_type_deleted": {"age_days": optional(NUMBER)},
    "template_created": {"template_kind": TEMPLATE_KIND},
    "template_deleted": {"template_kind": TEMPLATE_KIND, "age_days": optional(NUMBER)},
    # An agent asked for something and was told no, on purpose. Which rule
    # people run into is what a finer rights model is designed from; who and
    # what stays in the server log (see `agent_refusals`).
    "agent_request_refused": {
        "operation": one_of(
            "list_templates",
            "get_template",
            "run_template",
            "save_template",
            "update_template",
            "delete_template",
            "create_room",
            "create_room_from_yaml",
            "run_plugin_action",
        ),
        "reason": one_of(
            "not_found",
            "not_yours",
            "name_taken",
            "visibility_not_allowed",
            "invalid",
            "too_large",
            "has_warnings",
            "missing_agents",
            "agent_creation_console_only",
            "agents_not_created",
            "run_undone",
            "busy",
            "run_paused",
            "run_stopped",
            "repeat",
            "kickoff_ignored",
        ),
    },
    "room_link_created": {},
    "room_link_removed": {},
    "room_role_defined": {"exclusive": BOOLEAN},
    "room_role_deleted": {},
    "room_users_added": {"user_count": NUMBER},
    # People taken out of a room: by someone through Switch ("user"), or
    # because their platform said they left the channel ("platform").
    "room_users_removed": {
        "user_count": NUMBER,
        "removed_by_kind": one_of("user", "platform"),
    },
    # The inverse of the attaches: tried and dropped, as against never used.
    "reference_detached_from_room": {"reference_type": REFERENCE_TYPE},
    "document_detached_from_room": {},
    "package_detached_from_room": {},
    # Configured, not connected. Many of these and few `bridge_connected` is a
    # deployment whose setup is failing.
    "connector_configured": {
        "bridge_platform": BRIDGE_PLATFORM,
        "is_preconfigured": BOOLEAN,
    },
    "invitation_sent": {
        "delivery": one_of("sent", "not_configured", "failed", "not_requested"),
        "role": WORKSPACE_ROLE,
        # Addressed to one e-mail address, as against a link anyone may use.
        "addressed": BOOLEAN,
    },
    "invitation_accepted": {
        "age_hours": optional(NUMBER),
        "role": WORKSPACE_ROLE,
        # The account was made in the hour before: a sign-up the invitation
        # brought in, as against someone already using Switch.
        "new_account": BOOLEAN,
    },
    # A template run that made what it describes: which template, who ran it,
    # where (`server`: Switch ran it; `client`: Switch Console ran it itself
    # and reported it, counted once), and how many rooms and agents it made,
    # which only a run on the server knows.
    "template_run": {
        "template": TEMPLATE,
        "run_by_kind": one_of("user", "agent"),
        "ran_on": one_of("server", "client"),
        "room_count": optional(NUMBER),
        "agent_count": optional(NUMBER),
    },
    # A person's chat account on a messaging app linked to their Switch
    # account, once the account has confirmed it: with the code Switch showed
    # them (`code`), by tapping the number Switch sent it (`prompt`), or by
    # being signed in to Switch where the platform showed who they are
    # (`session`).
    "chat_account_linked": {
        "bridge_platform": BRIDGE_PLATFORM,
        "method": one_of("code", "prompt", "session"),
        # Since Switch first recorded the chat account: how long someone
        # used Switch's agents before linking an account.
        "hours_since_first_seen": optional(NUMBER),
    },
    # A service (GitHub, Linear, …) connected for the person's agents to use,
    # and how; taken away; and given to one of their agents.
    "service_connected": {
        "service": SERVICE,
        "method": one_of("oauth", "token"),
    },
    "service_disconnected": {"service": SERVICE, "age_days": optional(NUMBER)},
    "agent_service_granted": {"service": SERVICE},
    # A device of the person's that Switch runs agents on, enrolled and
    # removed. `adopted` is a device taking over one of their devices that was
    # not running, agents and all, rather than adding another.
    "device_enrolled": {
        "kind": one_of("console", "daemon", "ec2"),
        "adopted": BOOLEAN,
    },
    "device_removed": {
        "kind": one_of("console", "daemon", "ec2"),
        "age_days": optional(NUMBER),
    },
    # A person starting or stopping one of their managed agents.
    "managed_agent_state_changed": {
        "desired_state": one_of("running", "stopped"),
        "placement": PLACEMENT,
    },
    # A login for an AI provider given to one of the person's devices.
    "provider_login_given": {"provider": PROVIDER, "placement": PLACEMENT},
    # A model provider's login given to the person's Switch Cloud box once,
    # for every provider there that can use it, and taken back. `replaced`: it
    # took the place of one the box already had for that model provider.
    "box_model_login_given": {"model_provider": MODEL_PROVIDER, "replaced": BOOLEAN},
    "box_model_login_removed": {"model_provider": MODEL_PROVIDER},
    # The box's controller fetching a box model login, which it does when a
    # provider there signs in with it. As the login's giver's.
    "box_model_login_fetched": {"model_provider": MODEL_PROVIDER},
    # ── Room schedules ───────────────────────────────────────────────────────
    # Messages Switch posts to a room's agents on a timer (`room_schedules.py`).
    # Set up by a person (`set_by` user) or by an agent for its owner; a
    # schedule a switch-buddy set up is `by_buddy`, the "it comes back on its
    # own" half of onboarding.
    "room_schedule_created": {
        "schedule_kind": SCHEDULE_KIND,
        "set_by": one_of("user", "agent"),
        "by_buddy": BOOLEAN,
        "agent_count": NUMBER,
    },
    # One run falling due. `posted` went to the room; `paused` stopped the
    # schedule instead (its author lost the room, the agent that set it left,
    # or none of its agents are left); `skipped` held a run for a room that
    # takes no posts, or whose allowance for scheduled posts was spent. `late`
    # is a run sent after it was due, once.
    "room_schedule_fired": {
        "outcome": one_of("posted", "paused", "skipped"),
        "reason": one_of(
            "none",
            "author_lost_room",
            "setter_left",
            "no_agents",
            "room_read_only",
            "room_allowance",
        ),
        "schedule_kind": SCHEDULE_KIND,
        "by_buddy": BOOLEAN,
        "late": BOOLEAN,
    },
    # Deleted, or paused by a person or agent (a pause the scheduler made is a
    # `room_schedule_fired`).
    "room_schedule_removed": {
        "change": one_of("deleted", "paused"),
        "removed_by": one_of("user", "agent"),
        "schedule_kind": SCHEDULE_KIND,
        "by_buddy": BOOLEAN,
        "age_days": optional(NUMBER),
    },
    # ── Skills ───────────────────────────────────────────────────────────────
    # Server-side lifecycle events for Library skills (`telemetry/skills.py`).
    # Sent once the change commits, only when something changed (except an
    # agent's `save_skill` on an existing skill, and a confirmed reimport even
    # of an identical archive, which always send `skill_updated`). No skill
    # name, slug, file path, content or raw id leaves the deployment.
    "skill_created": {
        "origin": one_of("manual", "zip", "folder", "agent", "other"),
        "file_count": NUMBER,
        "has_scripts": BOOLEAN,
    },
    "skill_updated": {
        "change": one_of("edit", "reimport"),
        "updated_by_kind": ACTOR_KIND,
        "shared": BOOLEAN,
    },
    "skill_deleted": {
        "was_shared": BOOLEAN,
        "kept_copy": BOOLEAN,
        "agent_count": NUMBER,
        "age_days": optional(NUMBER),
    },
    "skill_shared": {
        "rejoined_agent_count": NUMBER,
    },
    "skill_unshared": {
        "kept_copy_count": NUMBER,
    },
    "skill_duplicated": {
        "copied_from": one_of("own", "shared", "kept_copy"),
        "file_count": NUMBER,
    },
    "skill_attached": {
        "agent_ref": AGENT_REF,
        "known_agent_type": KNOWN_AGENT_TYPE,
        "attached_by_kind": ACTOR_KIND,
        "skill_owner": one_of("self", "other"),
    },
    "skill_detached": {
        "agent_ref": AGENT_REF,
        "known_agent_type": KNOWN_AGENT_TYPE,
        "detached_by_kind": ACTOR_KIND,
    },
    "skill_attached_to_room": {
        "attached_by_kind": ACTOR_KIND,
        "skill_owner": one_of("self", "other"),
    },
    "skill_detached_from_room": {
        "detached_by_kind": ACTOR_KIND,
    },
    "skill_removed_by_admin": {
        "agent_count": NUMBER,
        "people_count": NUMBER,
        "kept_copy_count": NUMBER,
        "source_deleted": BOOLEAN,
    },
    "skill_sharing_setting_changed": {
        "enabled": BOOLEAN,
        "agent_count": NUMBER,
    },
    "bridge_disconnected": {
        # Which side of the bridge: always "collaboration" today; "agent" is
        # declared so the agent bridge can report the same events.
        "bridge": one_of("collaboration", "agent"),
        "bridge_platform": BRIDGE_PLATFORM,
        # Shutdown reasons plus every failure `bridge_connected` can carry.
        "reason": one_of(
            "shutdown",
            "restart",
            *sorted(BRIDGE_FAILURE_REASON.values - {"none"}),
        ),
    },
}


PropertyValue = str | int | float | bool

# What a caller hands over: None for an optional property it does not know,
# which is left off the wire.
EmittedValue = PropertyValue | None


def wire_name(event: str) -> str:
    """The prefixed name as the relay sees it."""
    return f"{EVENT_NAME_PREFIX}.{event}"


def event_spec(event: str) -> Mapping[str, PropertyType] | None:
    """What `event` declares, or None for an event the catalogue lacks."""
    return CATALOGUE.get(event)


def validate(event: str, properties: Mapping[str, EmittedValue]) -> None:
    """Raise unless `properties` is exactly what `event` declares.

    Checks the three things that would each, on their own, let something
    unintended reach the relay: an event nobody declared, a property nobody
    declared, and a value outside the set its property allows. A missing
    property is checked too — not for privacy but for the charts, since an
    event whose keys vary between emissions cannot be grouped on them. Only a
    property declared `optional` may be missing, or None.
    """
    spec = event_spec(event)
    if spec is None:
        raise TelemetryCatalogueError(
            f"{event!r} is not a telemetry event. Add it to CATALOGUE in "
            "telemetry/catalogue.py (and to docs/old/telemetry-events.md) "
            "rather than sending an undeclared one."
        )
    check_properties(event, spec, properties)


def check_properties(
    event: str,
    spec: Mapping[str, PropertyType],
    properties: Mapping[str, EmittedValue],
) -> None:
    """Raise unless `properties` is exactly what `spec` declares for `event`
    (`validate`)."""
    given = set(properties)
    declared = set(spec)
    if undeclared := sorted(given - declared):
        raise TelemetryCatalogueError(
            f"{event!r} does not declare {undeclared}. Every property must be "
            "in the catalogue: this is the check that stops an identifier or a "
            "free-text value reaching the relay by accident."
        )
    required = {name for name, kind in spec.items() if not isinstance(kind, _Optional)}
    if missing := sorted(required - given):
        raise TelemetryCatalogueError(
            f"{event!r} is missing {missing}. Every event of a name carries the "
            "same keys every time — pass the explicit 'none'/0/False rather "
            "than omitting one."
        )

    for name, value in properties.items():
        kind = spec[name]
        if value is None:
            if isinstance(kind, _Optional):
                continue
            raise TelemetryCatalogueError(
                f"{event!r}.{name} is required and was None. Only a property "
                "declared optional may be left out."
            )
        if reason := kind.check(value):
            raise TelemetryCatalogueError(f"{event!r}.{name}: {reason}.")
