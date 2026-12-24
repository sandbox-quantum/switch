"""Request bodies and wire shapes for the management routes.

Field names follow `docs/design/controller-contract-v1.md` wherever v1
implements the same message. Bodies a controller sends ignore unknown fields
(the contract's forward-compatibility rule), and a status report keeps them,
since it is stored and shown as sent. Bodies a person's client sends through
the gateway refuse unknown fields, so a misspelt key fails rather than being
dropped.

The JSON fixtures under `core/tests/switch_core/fixtures/agent_controllers/`
are the recorded form of these shapes; the controller's own tests parse the
same files.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    SerializerFunctionWrapHandler,
    StrictBool,
    field_validator,
    model_serializer,
    model_validator,
)

from switch_core.box_cluster import box_cluster_on
from switch_core.config import (
    ControllerRelease,
    compare_release_versions,
    release_line,
)
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentControllerOperation,
    SealedProviderLogin,
)
from switch_core.db.models import AgentDefinition as AgentDefinitionRow
from switch_core.management.advanced_config import validate_advanced_config
from switch_core.management.device_identity import DEVICE_ID_PATTERN
from switch_core.management.sealed_logins import PublicKey
from switch_core.process_lease import ProcessLeases
from switch_core.providers.advanced_fields import COMPACT_AT_TOKENS_KEY
from switch_core.providers.registry import AgentProviderId, with_new_agent_auto_mode
from switch_core.sealed_envelope import key_id
from switch_core.skill_delivery import (
    SkillPiece,
    build_skill_index,
    definition_skills,
    definition_skills_bytes,
    device_skill_problems,
    is_unavailable,
    skill_list_note,
)
from switch_core.skill_delivery import skill_pieces as _skill_pieces
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, get_skill_limits
from switch_core.skill_validation import (
    merge_assignment_skills as _merge_assignment_skills,
)
from switch_core.skill_validation import (
    validate_skill_content,
    validate_skill_files,
    validate_skill_name,
    validate_skill_total_bytes,
)
from switch_core.text_limits import bytes_refusal, json_bytes, length_refusal
from switch_core.working_directory import check_directory

Provider = AgentProviderId
ControllerKind = Literal["console", "daemon", "ec2"]
DesiredState = Literal["running", "stopped"]
Isolation = Literal["shared", "isolated"]

MAX_INSTRUCTIONS_BYTES = 32 * 1024
MAX_CONTROLLER_NAME_CHARS = 200
MAX_CONTROLLER_DESCRIPTION_CHARS = 500
MAX_STATUS_BYTES = 64 * 1024
# What a controller's result for one operation may hold: its output as
# compact JSON, and its failure's message. An output carries a provider's
# status, which a status report carries too, so it gets a report's budget.
MAX_OPERATION_OUTPUT_BYTES = 64 * 1024
MAX_OPERATION_MESSAGE_CHARS = 2_000
MAX_OPERATION_CODE_CHARS = 64

# What a controller says it can do, in its status (`controller.features`), so
# Core offers only what it accepts: every controller reports the same version.
# Absent from a controller older than the field, which can do none of them.
MAX_CONTROLLER_FEATURES = 32
CONTROLLER_FEATURE_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_FEATURE_RE = re.compile(CONTROLLER_FEATURE_PATTERN)
# It runs a `provider.login` with `method: "browser"`.
BROWSER_SIGN_IN_FEATURE = "provider.login.browser"
# A Kiro browser sign-in takes `params.kiro`, the account to sign in with.
KIRO_CHOICE_FEATURE = "provider.login.kiro_choice"
ISOLATED_SKILLS_FEATURE = "skills.isolated"
# It takes skills as pieces: an index of names and digests in its assignment,
# each piece downloaded by digest (`skill_delivery`), instead of inline bodies.
SKILL_PIECES_FEATURE = "skills.pieces"
ROOM_SKILLS_FEATURE = "skills.rooms"
# It takes box model logins (`providers/box_model_logins.py`).
MODEL_LOGINS_FEATURE = "provider.model_logins"
# It runs Antigravity on a Vertex AI login, its own or the box's, through its
# provider gateway.
ANTIGRAVITY_VERTEX_FEATURE = "provider.antigravity_vertex"
# It runs a `controller.restart`: something restarts it once it ends (Switch
# Console, or a service), which a controller run by hand lacks.
RESTART_FEATURE = "controller.restart"
# It refuses a `controller.restart` (`not_supervised`): it runs by hand, so
# ending it would only stop it. Today's and older releases say neither.
UNSUPERVISED_FEATURE = "controller.unsupervised"

# The first agent controller that takes `compactAtTokens` in an agent's
# advanced configuration (#2779, the dev build of 1aad61823f). An older one
# refuses a key it does not know and marks the agent's definition invalid, so
# its assignment leaves the key out (`takes_compact_at_tokens`). This assumes
# every controller at or above it contains #2779: a release cut from a branch
# without 1aad61823f would get the key and mark agents invalid again.
COMPACT_AT_TOKENS_MIN_CONTROLLER_VERSION = "0.33.5-dev.1036"

# Process states that must carry a reason code.
FAILED_PROCESS_STATES = frozenset({"crashed", "failed"})


def wire_time(value: datetime) -> str:
    """RFC 3339 in UTC with a `Z`, the contract's time format."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def wire_time_or_none(value: datetime | None) -> str | None:
    return None if value is None else wire_time(value)


class _ControllerBody(BaseModel):
    model_config = ConfigDict(extra="ignore")


# No box has a petabyte: a memory reading past this is refused.
MAX_MEMINFO_BYTES = 2**50
# No box runs anywhere near this many agent hosts: a count past it is refused.
MAX_VALVE_HOSTS = 1000
# The provider gateway's refusals since its controller started: far past any
# honest count, so none is refused.
MAX_GATEWAY_REFUSED = 1_000_000_000
# What boxes made before the daily call cap and the memory guard were removed
# still report. Taken out of a report before it is read, so it is neither
# stored nor refused, and nothing is logged for it.
RETIRED_MACHINE_STATUS_FIELDS = (
    "gateway_calls_today",
    "gateway_capped",
    "gateway_daily_cap",
    "gateway_cap_source",
    "guard_stops",
    "memory_note",
    "memory_note_box_bytes",
    "memory_note_shmem_bytes",
)
RETIRED_AGENT_STATUS_FIELDS = ("ai_calls_today",)


def _without(data: Any, names: tuple[str, ...]) -> Any:
    if not isinstance(data, dict):
        return data
    return {key: value for key, value in data.items() if key not in names}


class _StatusBody(BaseModel):
    model_config = ConfigDict(extra="allow")


class _GatewayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Shared pieces ─────────────────────────────────────────────────────────────


class Platform(_StatusBody):
    os: str
    arch: str
    os_version: str


class SkillV1(_GatewayBody):
    """A Switch-managed skill (system or attached Library skill) installed as
    `<name>/SKILL.md` (with optional companion files) inside the session's
    isolated provider directory."""

    name: str
    content: str
    files: dict[str, str] | None = None

    @field_validator("name")
    @classmethod
    def _name_is_safe(cls, value: str) -> str:
        return validate_skill_name(value)

    @field_validator("content")
    @classmethod
    def _content_fits(cls, value: str) -> str:
        limits = get_skill_limits()
        return validate_skill_content(
            value,
            max_bytes=max(limits.max_skill_bytes, DEFAULT_SKILL_LIMITS.max_skill_bytes),
        )

    @field_validator("files")
    @classmethod
    def _files_are_safe(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        limits = get_skill_limits()
        return validate_skill_files(
            value,
            enforce_allowlist=False,
            max_extra_files=max(
                limits.max_extra_files, DEFAULT_SKILL_LIMITS.max_extra_files
            ),
            max_file_bytes=max(
                limits.max_file_bytes, DEFAULT_SKILL_LIMITS.max_file_bytes
            ),
        )

    @model_validator(mode="after")
    def _total_size_fits(self) -> SkillV1:
        limits = get_skill_limits()
        validate_skill_total_bytes(
            self.content,
            self.files,
            max_total_bytes=max(
                limits.max_total_bytes, DEFAULT_SKILL_LIMITS.max_total_bytes
            ),
        )
        return self

    @model_serializer(mode="wrap")
    def _omit_empty_files(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        dumped: dict[str, Any] = handler(self)
        if not dumped.get("files"):
            dumped.pop("files", None)
        return dumped


class DefinitionV1(_GatewayBody):
    """The v1 agent definition, as a person's client submits it."""

    provider: Provider
    model: str | None = None
    # The provider's "Advanced configuration", checked against its schema in
    # `advanced_config`.
    advanced_config: dict[str, Any] = Field(default_factory=dict)
    instructions: str = ""
    # Template/agent skills (`{name, content}`), installed as `<name>/SKILL.md`.
    skills: list[SkillV1] = Field(default_factory=list)
    # The provider's own automatic review: safe actions run, risky ones still
    # ask. A body without it gets its provider's default for a new agent
    # (`_auto_mode_from_provider`); the False here only stands in for a body
    # whose provider is invalid, which is refused anyway. A stored definition
    # without the key predates it and reads as off (`stored_definition`).
    auto_mode: bool = False
    # Bypass: every permission check skipped. Wins over `auto_mode`.
    auto_approve: bool = False
    directory: str | None = None
    # `shared`: the agent host runs inside its machine's controller.
    # `isolated`: it runs as a process of its own (a systemd unit on a cloud
    # machine, which runs every agent isolated).
    isolation: Isolation = "shared"

    @model_validator(mode="before")
    @classmethod
    def _auto_mode_from_provider(cls, data: Any) -> Any:
        return with_new_agent_auto_mode(data)

    @field_validator("instructions")
    @classmethod
    def _instructions_fit(cls, value: str) -> str:
        if len(value.encode()) > MAX_INSTRUCTIONS_BYTES:
            raise ValueError(
                f"instructions must be at most {MAX_INSTRUCTIONS_BYTES} bytes"
            )
        return value

    @field_validator("directory")
    @classmethod
    def _directory_is_a_place_to_work(cls, value: str | None) -> str | None:
        return None if value is None else check_directory(value)

    @field_validator("skills")
    @classmethod
    def _skills_fit(cls, value: list[SkillV1]) -> list[SkillV1]:
        limits = get_skill_limits()
        max_skills = max(
            limits.max_skills_per_agent, DEFAULT_SKILL_LIMITS.max_skills_per_agent
        )
        if len(value) > max_skills:
            raise ValueError(f"skills must contain at most {max_skills} entries")
        names = [s.name for s in value]
        if len(names) != len(set(names)):
            raise ValueError("skill names must be unique")
        return value

    @model_validator(mode="after")
    def _advanced_config_fits_the_provider(self) -> DefinitionV1:
        validate_advanced_config(self.provider, self.advanced_config)
        return self


# ── Controller-facing requests ────────────────────────────────────────────────


class EnrollmentCodeProof(_ControllerBody):
    kind: Literal["enrollment_code"]
    code: str


def _controller_name(value: str) -> str:
    """A machine's name, trimmed, and refused when nothing is left."""
    trimmed = value.strip()
    if not trimmed:
        raise ValueError("a device's name must not be blank")
    return trimmed


def _controller_description(value: str | None) -> str | None:
    """A machine's description, trimmed; blank is no description."""
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed or None


class ControllerDescription(_ControllerBody):
    """What a controller says about itself when it enrolls.

    `description` is the owner's note on what the machine is for, given at
    enrollment (`--description`) and editable afterwards; absent is none."""

    kind: ControllerKind
    name: str = Field(min_length=1, max_length=MAX_CONTROLLER_NAME_CHARS)
    description: str | None = Field(
        default=None, max_length=MAX_CONTROLLER_DESCRIPTION_CHARS
    )
    platform: Platform
    version: str
    # Which machine, OS account and data folder it runs from (`management/device_identity.py`);
    # absent from a controller that cannot tell, or is older than this field.
    device_id: str | None = Field(default=None, pattern=DEVICE_ID_PATTERN)

    @field_validator("name")
    @classmethod
    def _name_is_not_blank(cls, value: str) -> str:
        return _controller_name(value)

    @field_validator("description")
    @classmethod
    def _blank_description_is_none(cls, value: str | None) -> str | None:
        return _controller_description(value)


class EnrollRequest(_ControllerBody):
    proof: EnrollmentCodeProof
    controller: ControllerDescription
    public_key: PublicKey | None = None


class TokenRequest(_ControllerBody):
    credential: str


class StatusControllerInfo(_StatusBody):
    version: str
    protocol: int
    assignment_revision: int
    # Who moves it onto another release: itself, following the release Core
    # names, or Switch Console, which runs it (on an SSH host, say) and
    # replaces its bundle. Absent from a controller older than this field.
    updated_by: Literal["self", "console"] | None = None
    # When this controller process started, so a restart shows as a new start
    # time: a cloud machine's controller naming a new one is counted as a
    # restart (`switch.hosted.controller_restarts`). Absent from a controller
    # older than this field.
    started_at: datetime | None = None
    # What it can do (`MAX_CONTROLLER_FEATURES`). Absent from a controller
    # older than this field. An entry Core can't read is dropped rather than
    # refusing the report, which carries everything else about the machine.
    features: list[str] | None = None

    @field_validator("features", mode="before")
    @classmethod
    def _keep_readable_features(cls, value: object) -> list[str] | None:
        if not isinstance(value, list):
            return None
        kept: list[str] = []
        for entry in value:
            if (
                isinstance(entry, str)
                and _FEATURE_RE.fullmatch(entry)
                and entry not in kept
            ):
                kept.append(entry)
            if len(kept) == MAX_CONTROLLER_FEATURES:
                break
        return kept


class MachineStatus(_StatusBody):
    platform: Platform
    disk_free_bytes: int
    disk_total_bytes: int
    mem_free_bytes: int
    mem_total_bytes: int
    sessions_running: int
    sessions_max: int
    # The absolute directory the controller makes agents' workspaces in. A
    # controller older than this field does not send it.
    workspaces_dir: str | None = None
    # Which machine, OS account and data folder it runs from (`management/device_identity.py`),
    # kept as the controller's `device_hash` and not in its stored status.
    # Checked where it is used, not here: a malformed one must not cost the
    # rest of the report.
    device_id: str | None = None
    # The box's own memory from /proc/meminfo (AnonPages and Cached), in
    # bytes, for the cost model and the live page. Absent where the
    # controller has no /proc (macOS), and from controllers older than these.
    mem_anon_bytes: int | None = Field(
        default=None, ge=0, le=MAX_MEMINFO_BYTES, strict=True
    )
    mem_cached_bytes: int | None = Field(
        default=None, ge=0, le=MAX_MEMINFO_BYTES, strict=True
    )
    # The box valve's memory problem: "unprotected" when it has never
    # read the box's memory (it parks and refuses nothing for memory), or
    # "failing" while readings fail after good ones (new starts wait). Absent
    # when readings are fine, the valve is off, or the controller is older.
    valve_memory: Literal["unprotected", "failing"] | None = None
    # Which disk `disk_free_bytes` and `disk_total_bytes` measure: "workspace"
    # when a box's controller has the agents' own volume measured (its
    # launcher), "unknown" otherwise. Absent from older controllers, whose
    # figure is their own data folder. The apps show a disk only for "workspace".
    # Any other value is stored as "unknown", never refused: a bad mark must not
    # cost the box its whole report (heartbeat, memory, agents).
    disk_scope: Literal["workspace", "unknown"] | None = None

    @field_validator("disk_scope", mode="before")
    @classmethod
    def _disk_scope_or_unknown(cls, value: object) -> str | None:
        if value is None:
            return None
        return (
            value
            if value in ("workspace", "unknown") and isinstance(value, str)
            else "unknown"
        )

    # The box valve's agent hosts on the hub, and how many joined it.
    # Absent where the valve is off, and from controllers older than these.
    valve_hosts: int | None = Field(default=None, ge=0, le=MAX_VALVE_HOSTS, strict=True)
    valve_hosts_joined: int | None = Field(
        default=None, ge=0, le=MAX_VALVE_HOSTS, strict=True
    )
    # The provider gateway: agents it fronts and calls it refused. Declared
    # and bounded so a box can't store anything else under these names.
    gateway_agents: int | None = Field(
        default=None, ge=0, le=MAX_VALVE_HOSTS, strict=True
    )
    gateway_refused: int | None = Field(
        default=None, ge=0, le=MAX_GATEWAY_REFUSED, strict=True
    )
    # Since the controller started: sessions its box valve parked. A bounded
    # int, so a report can't put anything else in the hosted metrics. Absent
    # where the valve is off, and from older controllers.
    valve_parks: int | None = Field(default=None, ge=0, le=1_000_000, strict=True)
    # How busy the box's processors were since its previous report, as a
    # share of the processors it sees, from its /proc/stat. The box can make this up
    # (its owner's agents run there), like its memory and disk: for
    # dashboards only, never billing, limits or placement. Absent where the
    # controller can't read it, and from controllers older than this field.
    cpu_used_percent: float | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_fields(cls, data: Any) -> Any:
        return _without(data, RETIRED_MACHINE_STATUS_FIELDS)


class ProviderStatus(_StatusBody):
    provider: str
    installed: bool
    version: str | None
    auth: str
    auth_source: str | None
    checked_at: str
    reason: str | None = None
    # The model provider whose box model login the provider signs in with,
    # where that is its login (`auth_source` "sealed"); absent otherwise.
    box_model_login: str | None = Field(default=None, max_length=64)


class ToolStatus(_StatusBody):
    tool: str
    state: str
    reason: str | None = None


class AgentSessions(_StatusBody):
    active: int
    ids: list[str]


class AgentLetGo(BaseModel):
    """The box let one of this agent's messages go for waiting too long for room
    (`waiting_too_long`). A fixed reason and a time only, so a box can't put text in front of its owner."""

    model_config = ConfigDict(extra="forbid")
    at: str = Field(max_length=40)
    reason: Literal["timed_out"]


class AgentStatus(_StatusBody):
    agent_id: str
    applied_revision: int | None
    process: str
    attached: bool
    sessions: AgentSessions
    # Where the agent's sessions stand (shown as Running, Back in a moment or
    # Resting). Only these three values are accepted, so a box can't put
    # arbitrary text in its owner's Console. Absent from older controllers.
    session: Literal["active", "waking", "parked"] | None = None
    restarts_10m: int
    oom_kills: int
    # The absolute working directory the agent runs in; null before the
    # controller resolved one, absent from a controller older than this field.
    directory: str | None = None
    since: str
    reason: str | None = None
    detail: str | None = None
    # The last message the box let go for waiting too long; absent from older controllers.
    let_go: AgentLetGo | None = None
    # Whether any of its sessions is mid-turn (working versus idle). Strictly a
    # boolean, so a box can't put anything else there; absent when its host doesn't report it.
    busy: StrictBool | None = None

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_fields(cls, data: Any) -> Any:
        return _without(data, RETIRED_AGENT_STATUS_FIELDS)

    @model_validator(mode="after")
    def _failure_has_a_reason(self) -> AgentStatus:
        if self.process in FAILED_PROCESS_STATES and not self.reason:
            raise ValueError(f"an agent whose process is {self.process} needs a reason")
        return self


class StatusReport(_StatusBody):
    seq: int = Field(ge=0)
    observed_at: str
    controller: StatusControllerInfo
    machine: MachineStatus
    providers: list[ProviderStatus]
    tools: list[ToolStatus]
    agents: list[AgentStatus]

    @model_validator(mode="wrap")
    @classmethod
    def _as_before_boxes_without_a_box_cluster(
        cls, data: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        """Without a box cluster, a report is read as it was before boxes: the
        fields boxes declared are kept as sent, as `extra="allow"` keeps any
        undeclared one, nothing is dropped, and none of them can refuse it."""
        if cls is StatusReport and not box_cluster_on():
            return _BeforeBoxesStatusReport.model_validate(data)  # type: ignore[return-value]
        return handler(data)


class _BeforeBoxesMachineStatus(MachineStatus):
    mem_anon_bytes: Any = None
    mem_cached_bytes: Any = None
    valve_memory: Any = None
    disk_scope: Any = None
    valve_hosts: Any = None
    valve_hosts_joined: Any = None
    gateway_agents: Any = None
    gateway_refused: Any = None
    valve_parks: Any = None
    cpu_used_percent: Any = None

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_fields(cls, data: Any) -> Any:
        # As before boxes: kept as sent, never dropped.
        return data

    @field_validator("disk_scope", mode="before")
    @classmethod
    def _disk_scope_or_unknown(cls, value: object) -> Any:
        # As before boxes: any value, kept as sent.
        return value


class _BeforeBoxesAgentStatus(AgentStatus):
    session: Any = None
    let_go: Any = None
    busy: Any = None

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_fields(cls, data: Any) -> Any:
        # As before boxes: kept as sent, never dropped.
        return data


class _BeforeBoxesStatusReport(StatusReport):
    machine: _BeforeBoxesMachineStatus
    # The narrower element type is the point, so list's invariance check
    # doesn't apply here.
    agents: list[_BeforeBoxesAgentStatus]  # type: ignore[assignment]


class BrowserSignInProgress(_ControllerBody):
    """Where a browser sign-in stands on the machine: the page to open, the
    code to type there when the provider shows one (a device code), and
    whether the CLI waits for a code pasted back from the page."""

    url: str = Field(max_length=2048, pattern=r"^https://[^\s]+$")
    user_code: str | None = Field(default=None, max_length=64)
    needs_code: StrictBool


class ProgressRequest(_ControllerBody):
    message: str = Field(max_length=500)
    sign_in: BrowserSignInProgress | None = None


# What a sign-in page shows to paste back: printable ASCII on one line.
SIGN_IN_CODE_PATTERN = r"^[\x21-\x7e]{1,2048}$"


# Not strict, as the onboarding's new bodies are not: a field it does not know
# is ignored rather than refused, so adding it raises no gateway-api revision.
class SignInCodeRequest(BaseModel):
    code: str = Field(pattern=SIGN_IN_CODE_PATTERN)

    @field_validator("code", mode="before")
    @classmethod
    def _trimmed(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


# An AWS region's name, as Kiro's Identity Center region is given.
_AWS_REGION_PATTERN = r"^[a-z]{2}(-[a-z]+)+-\d{1,2}$"


class KiroSignInChoice(BaseModel):
    """Which account a Kiro browser sign-in is with, as `kiro-cli login`
    offers them by device flow: an AWS Builder ID, Google, GitHub, or the
    organization's IAM Identity Center at its start URL and region."""

    model_config = ConfigDict(extra="forbid")

    via: Literal["builder-id", "google", "github", "identity-center"]
    start_url: str | None = Field(default=None, max_length=512)
    region: str | None = Field(default=None, pattern=_AWS_REGION_PATTERN)

    @field_validator("start_url", "region", mode="before")
    @classmethod
    def _trimmed(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _identity_center_has_where(self) -> Self:
        if self.via == "identity-center":
            if not self.start_url or not self.start_url.startswith("https://"):
                raise ValueError(
                    "An Identity Center sign-in needs its start URL, an https:// address."
                )
            if not self.region:
                raise ValueError("An Identity Center sign-in needs its region.")
        elif self.start_url is not None or self.region is not None:
            raise ValueError(
                "Only an Identity Center sign-in takes a start URL and region."
            )
        return self

    def as_param(self) -> dict[str, str]:
        """The operation's `params.kiro`."""
        if self.via == "identity-center":
            assert self.start_url is not None and self.region is not None
            return {"via": self.via, "start_url": self.start_url, "region": self.region}
        return {"via": self.via}


class StartBrowserLoginRequest(BaseModel):
    """What a browser sign-in is started with: for Kiro, the account chosen;
    nothing otherwise."""

    model_config = ConfigDict(extra="forbid")

    kiro: KiroSignInChoice | None = None


class OperationFailure(_ControllerBody):
    code: str = Field(max_length=MAX_OPERATION_CODE_CHARS)
    message: str


class OperationResultRequest(_ControllerBody):
    outcome: Literal["succeeded", "failed"]
    output: dict[str, Any] | None = None
    error: OperationFailure | None = None

    @model_validator(mode="after")
    def _outcome_matches(self) -> OperationResultRequest:
        if self.outcome == "failed" and self.error is None:
            raise ValueError("a failed result needs an error")
        if self.outcome == "succeeded" and self.error is not None:
            raise ValueError("a succeeded result carries no error")
        return self

    def refusal(self) -> str | None:
        """Why the result is too large to store, or None when it fits. The
        route refuses it with this and records the operation as failed, so
        it does not wait out its lease for a result that will never fit."""
        if self.output is not None:
            refusal = bytes_refusal(
                "The operation's output",
                json_bytes(self.output),
                MAX_OPERATION_OUTPUT_BYTES,
            )
            if refusal is not None:
                return refusal
        if self.error is not None:
            return length_refusal(
                "The operation's error message",
                self.error.message,
                MAX_OPERATION_MESSAGE_CHARS,
            )
        return None

    def stored(self) -> dict[str, Any]:
        if self.outcome == "failed":
            assert self.error is not None
            return {"outcome": "failed", "error": self.error.model_dump()}
        result: dict[str, Any] = {"outcome": "succeeded"}
        if self.output is not None:
            result["output"] = self.output
        return result


class _ControllerStreamBody(_ControllerBody):
    """The connection open and beat. Unknown fields are ignored as on every
    controller body, except `placements`: Core no longer tracks where a
    controller's sessions are, and a controller still reporting them is
    refused so the mismatch is seen rather than silently dropped."""

    @model_validator(mode="before")
    @classmethod
    def _placements_refused(cls, data: Any) -> Any:
        if isinstance(data, dict) and "placements" in data:
            raise ValueError(
                "placements is not accepted: Switch tracks only whether a "
                "controller-backed agent is connected, not where its sessions are"
            )
        return data


class ControllerConnectionRequest(_ControllerStreamBody):
    """Opening the controller's stream: where to resume each of its agents.

    A cursor is a sequence number in that agent's own buffer, or `"head"`. An
    agent left out starts at its head.
    """

    client: str | None = None
    client_version: str | None = None
    cursors: dict[str, int | Literal["head"]]

    @field_validator("cursors")
    @classmethod
    def _cursors_are_sequences(
        cls, value: dict[str, int | Literal["head"]]
    ) -> dict[str, int | Literal["head"]]:
        for agent_id, cursor in value.items():
            if isinstance(cursor, int) and cursor < 0:
                raise ValueError(f"cursor for {agent_id} must not be negative")
        return value

    def resume_cursors(self) -> dict[str, int | None]:
        return {
            agent_id: None if cursor == "head" else cursor
            for agent_id, cursor in self.cursors.items()
        }


# ── Gateway requests ──────────────────────────────────────────────────────────


class ConsoleControllerRequest(_GatewayBody):
    name: str = Field(min_length=1, max_length=MAX_CONTROLLER_NAME_CHARS)
    description: str | None = Field(
        default=None, max_length=MAX_CONTROLLER_DESCRIPTION_CHARS
    )
    kind: Literal["console"]
    platform: Platform
    version: str
    public_key: PublicKey | None = None
    # As a controller enrolling by code says it (`ControllerDescription`).
    device_id: str | None = Field(default=None, pattern=DEVICE_ID_PATTERN)

    @field_validator("name")
    @classmethod
    def _name_is_not_blank(cls, value: str) -> str:
        return _controller_name(value)

    @field_validator("description")
    @classmethod
    def _blank_description_is_none(cls, value: str | None) -> str | None:
        return _controller_description(value)


class _ControllerDetailsChange(BaseModel):
    """Rename a machine or change its description. Either or both; a key left
    out is left as it is, and `description: null` (or blank) clears it — read
    `model_fields_set`, not the value."""

    name: str | None = Field(
        default=None, min_length=1, max_length=MAX_CONTROLLER_NAME_CHARS
    )
    description: str | None = Field(
        default=None, max_length=MAX_CONTROLLER_DESCRIPTION_CHARS
    )

    @field_validator("name")
    @classmethod
    def _name_is_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("a device's name cannot be cleared")
        return _controller_name(value)

    @field_validator("description")
    @classmethod
    def _blank_description_is_none(cls, value: str | None) -> str | None:
        return _controller_description(value)

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("give a name, a description, or both")
        return self


class UpdateControllerRequest(_ControllerDetailsChange):
    """The owner's change, through the gateway."""

    model_config = ConfigDict(extra="forbid")


class ControllerInfoRequest(_ControllerDetailsChange):
    """The controller's own change (`switch-agent-controller set-info`), and
    the key its provider logins are sealed to, which a controller enrolled
    before it made one registers once."""

    model_config = ConfigDict(extra="ignore")

    public_key: PublicKey | None = None

    @field_validator("public_key")
    @classmethod
    def _key_is_not_cleared(cls, value: PublicKey | None) -> PublicKey:
        if value is None:
            raise ValueError("a controller's public key cannot be cleared")
        return value


class CreateManagedAgentRequest(_GatewayBody):
    name: str
    description: str
    display_name: str | None = None
    # Null for the icon its name generates (`agent_icon.generated_icon_url`),
    # or for no icon when the server has third-party avatars off.
    icon_url: str | None = None
    controller_id: str | None
    desired_state: DesiredState
    definition: DefinitionV1


class PutManagedAgentRequest(_GatewayBody):
    controller_id: str | None
    desired_state: DesiredState
    definition: DefinitionV1


class PatchManagedAgentRequest(_GatewayBody):
    """Any subset of the three. `controller_id: null` unplaces the agent, so a
    key that is absent and a key that is null mean different things — read
    `model_fields_set`, not the value."""

    definition: DefinitionV1 | None = None
    desired_state: DesiredState | None = None
    controller_id: str | None = None


class CreateOperationRequest(_GatewayBody):
    controller_id: str
    agent_id: str | None = None
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)


# ── Wire shapes ───────────────────────────────────────────────────────────────


def stored_definition(definition: dict[str, Any]) -> dict[str, Any]:
    """A stored v1 definition with the fields it may predate filled in as they
    read: a definition saved before `auto_mode` existed has it off."""
    result = {**definition, "auto_mode": definition.get("auto_mode", False)}
    if isinstance(result.get("skills"), list):
        result["skills"] = _merge_assignment_skills(
            [s for s in result["skills"] if isinstance(s, dict)], None
        )
    return result


def assignment_entry(
    row: AgentDefinitionRow,
    agent: Agent,
    *,
    workspace_archived: bool,
    room_settings: dict[str, dict[str, Any]],
    attached_skills: list[dict[str, Any]] | None = None,
    skill_pieces: bool = False,
    compact_at_tokens: bool,
    room_skill_pieces: Mapping[str, Sequence[SkillPiece]] | None = None,
) -> dict[str, Any]:
    """An `AgentAssignment`: the stored v1 definition, plus the agent's `name`,
    `display_name` and `icon_url` read from its own row.

    The definition is the v1 shape, `directory` included, rather than the
    target contract's (which nests it as `local.directory` and adds fields v1
    does not have); `agent-controllers-v1.md` defines it this way.

    In an archived workspace every agent is assigned stopped, whatever its
    owner set, and kept: the controller stops it and starts it again once the
    workspace is restored, where leaving it out would have it removed. A
    suspended agent is assigned stopped the same way, until its suspension is
    lifted (`accounts/suspension.py`).

    `room_settings` are what the agent runs with in particular rooms
    (`room_settings.py`), by room id, sent only when there are any: a
    controller from before them drops the field unread.

    With `skill_pieces` (a controller that reports `skills.pieces`), the
    agent's skills go as `skill_index`, names and digests only, always present
    even when empty; the controller downloads each piece it lacks. Otherwise
    they go inline as `skills`, as before. An attached skill whose stored
    files couldn't be read or rendered (`unavailable_skill`) keeps its place
    under the skill limit, and is named in the index only. `room_skill_pieces`
    are the room skills it gets on its device, by room id, for a controller
    that also reports `skills.rooms`: they join the index's pool and its
    `rooms` map, never inline.

    Without `compact_at_tokens` (a controller older than the setting),
    `compactAtTokens` is left out of the advanced configuration, the room
    settings' included, so the controller doesn't refuse the definition."""
    definition = row.definition
    advanced_config = definition.get("advanced_config", {})
    if not compact_at_tokens:
        advanced_config = _without_compact_at_tokens(advanced_config)
        room_settings = {
            room_id: {
                **settings,
                "advanced_config": _without_compact_at_tokens(
                    settings["advanced_config"]
                ),
            }
            if "advanced_config" in settings
            else settings
            for room_id, settings in room_settings.items()
        }
    effective_skills = _merge_assignment_skills(
        list(definition.get("skills") or []), attached_skills
    )
    skills_field: dict[str, Any]
    if skill_pieces:
        # A skill whose stored files can't be read now stays named, by a
        # digest no piece has: the controller keeps the version it has and
        # says the skill failed, rather than publishing the agent without it.
        skills_field = {
            "skill_index": build_skill_index(
                _skill_pieces(effective_skills),
                unavailable=[
                    str(s["name"]) for s in effective_skills if is_unavailable(s)
                ],
                rooms=room_skill_pieces,
            )
        }
    else:
        # An older controller drops a skill it can't be sent, as before.
        inline = [s for s in effective_skills if not is_unavailable(s)]
        skills_field = {"skills": inline} if inline else {}
    stopped = workspace_archived or agent.suspended_at is not None
    return {
        "agent_id": row.agent_id,
        "owner_id": row.owner_id,
        "revision": row.revision,
        "desired_state": "stopped" if stopped else row.desired_state,
        "definition": {
            "name": agent.name,
            "display_name": agent.display_name,
            "icon_url": agent.icon_url,
            "provider": definition["provider"],
            "model": definition.get("model"),
            "advanced_config": advanced_config,
            "instructions": definition.get("instructions", ""),
            **skills_field,
            "auto_mode": definition.get("auto_mode", False),
            "auto_approve": definition.get("auto_approve", False),
            "directory": definition.get("directory"),
            "isolation": definition.get("isolation", "shared"),
            **({"room_settings": room_settings} if room_settings else {}),
        },
    }


def _without_compact_at_tokens(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key != COMPACT_AT_TOKENS_KEY}


def operation_wire(operation: AgentControllerOperation) -> dict[str, Any]:
    """An `Operation` as a controller sees it. `lease_expires_at` is present only
    while the operation is claimed."""
    wire: dict[str, Any] = {
        "id": operation.id,
        "kind": operation.kind,
        "agent_id": operation.agent_id,
        "params": operation.params,
        "created_at": wire_time(operation.created_at),
    }
    if operation.state == "claimed" and operation.lease_expires_at is not None:
        wire["lease_expires_at"] = wire_time(operation.lease_expires_at)
    return wire


def operation_view(
    operation: AgentControllerOperation, *, with_output: bool
) -> dict[str, Any]:
    """An operation as its owner sees it in the gateway: everything, state
    included, but a sealed login it carries for its controller alone.
    Without `with_output`, its result leaves out the output, as a list of
    operations does unless asked: its outcome and error stay."""
    result = operation.result
    if not with_output and result is not None and "output" in result:
        result = {key: value for key, value in result.items() if key != "output"}
    return {
        "id": operation.id,
        "controller_id": operation.controller_id,
        "agent_id": operation.agent_id,
        "kind": operation.kind,
        "params": {k: v for k, v in (operation.params or {}).items() if k != "sealed"},
        "state": operation.state,
        "lease_expires_at": wire_time_or_none(operation.lease_expires_at),
        "result": result,
        "progress": operation.progress,
        "created_by": operation.created_by,
        "created_at": wire_time(operation.created_at),
        "updated_at": wire_time(operation.updated_at),
    }


def workspaces_dir_of(controller: AgentController) -> str | None:
    """The workspaces directory the controller last reported, or None when
    its last report did not carry one."""
    if controller.status is None:
        return None
    machine = controller.status.get("machine")
    directory = machine.get("workspaces_dir") if isinstance(machine, dict) else None
    return directory if isinstance(directory, str) and directory else None


def connection_view(
    controller: AgentController, leases: ProcessLeases
) -> dict[str, Any] | None:
    """The controller's connection as last recorded: the current one, or the
    last one once its socket went. None when none was ever recorded.

    A connection the row shows open whose holding process is no longer
    alive is shown as ended when and why that process stopped holding it:
    `server_shutdown` at its lease's `stopped_at`, or `server_lost` after its
    last renewal (when unknown once the lease is pruned)."""
    if controller.connected_at is None:
        return None
    disconnected_at = controller.disconnected_at
    reason = controller.disconnect_reason
    if disconnected_at is None and not leases.holds(controller.connection_process_id):
        disconnected_at, reason = leases.ended(controller.connection_process_id)
    return {
        "connected_at": wire_time(controller.connected_at),
        "disconnected_at": wire_time_or_none(disconnected_at),
        "disconnect_reason": reason,
    }


def updated_by_console(controller: AgentController) -> bool:
    """Whether Switch Console updates this controller: Console's own, or one
    Console runs elsewhere and says so in its status. Either ships with
    Console and cannot follow the release Core names."""
    if controller.kind == "console":
        return True
    info = (controller.status or {}).get("controller") or {}
    return info.get("updated_by") == "console"


def release_for(
    controller: AgentController, release: ControllerRelease | None
) -> ControllerRelease | None:
    """The release this controller is told to run. None for one Switch Console
    updates, whatever is set, and for one whose reported version isn't on the
    release's line (`release_line`): a dev build is never named a stable
    release, nor the reverse, and a controller that reported no readable
    version is named nothing."""
    if release is None or updated_by_console(controller):
        return None
    running = release_line(controller.version)
    return (
        release
        if running is not None and running == release_line(release.version)
        else None
    )


def release_withheld_view(
    controller: AgentController, release: ControllerRelease | None
) -> dict[str, str] | None:
    """Why the release Switch names is not named to this controller, when the
    line rule (`release_for`) is why: it runs a version on the other line.
    Null otherwise, a controller Switch Console updates included."""
    if release is None or updated_by_console(controller):
        return None
    running = release_line(controller.version)
    named = release_line(release.version)
    if running is None or named is None or running == named:
        return None
    return {
        "reason": "different_line",
        "named": release.version,
        "running": controller.version or "",
    }


def controller_release_view(
    controller: AgentController, release: ControllerRelease | None
) -> dict[str, str] | None:
    """The release the controller is told to run, or null when it is told none."""
    wanted = release_for(controller, release)
    if wanted is None:
        return None
    return {"version": wanted.version, "url": wanted.url, "sha256": wanted.sha256}


def release_view(
    controller: AgentController, release: ControllerRelease | None
) -> dict[str, Any] | None:
    """Whether the controller runs the release it is told to run: the version
    wanted, the one it last reported, whether they are the same, and whether
    it runs an older one (`behind`; false for the same release or a newer one,
    null when the two can't be ranked). Null when it is told none."""
    release = release_for(controller, release)
    if release is None:
        return None
    order = (
        None
        if controller.version is None
        else compare_release_versions(controller.version, release.version)
    )
    return {
        "wanted": release.version,
        "running": controller.version,
        "current": controller.version == release.version,
        "behind": None if order is None else order < 0,
    }


def controller_view(
    controller: AgentController,
    state: str,
    leases: ProcessLeases,
    release: ControllerRelease | None,
) -> dict[str, Any]:
    return {
        "id": controller.id,
        "name": controller.name,
        "description": controller.description,
        "kind": controller.kind,
        "platform": controller.platform,
        "version": controller.version,
        "release": release_view(controller, release),
        "release_withheld": release_withheld_view(controller, release),
        "browser_sign_in": can_sign_in_through_a_browser(controller),
        "model_logins": takes_model_logins(controller),
        "antigravity_vertex": runs_antigravity_on_vertex(controller),
        "can_restart": can_restart(controller),
        "state": state,
        "last_seen_at": wire_time_or_none(controller.last_seen_at),
        "connection": connection_view(controller, leases),
        "status": controller.status,
        "assignment_revision": controller.assignment_revision,
        "workspaces_dir": workspaces_dir_of(controller),
        "public_key": public_key_view(controller),
        "created_at": wire_time(controller.created_at),
        "revoked_at": wire_time_or_none(controller.revoked_at),
    }


def can_sign_in_through_a_browser(controller: AgentController) -> bool:
    """Whether the controller runs a browser sign-in: one that says so in its
    status. Which providers it signs in that way is the client's list, as
    before."""
    return BROWSER_SIGN_IN_FEATURE in (controller.features or [])


def takes_kiro_choice(controller: AgentController) -> bool:
    """Whether a Kiro browser sign-in on the controller takes the account to
    sign in with: one that says so in its status."""
    return KIRO_CHOICE_FEATURE in (controller.features or [])


def takes_model_logins(controller: AgentController) -> bool:
    """Whether the controller takes box model logins: one that says so in its
    status."""
    return MODEL_LOGINS_FEATURE in (controller.features or [])


def runs_antigravity_on_vertex(controller: AgentController) -> bool:
    """Whether the controller runs Antigravity on a Vertex AI login through
    its provider gateway: one that says so in its status. Only a Switch Cloud
    box does; elsewhere Antigravity signs in to Vertex AI itself, as it
    always has."""
    return ANTIGRAVITY_VERTEX_FEATURE in (controller.features or [])


def can_restart(controller: AgentController) -> bool | None:
    """Whether the controller restarts itself when asked: true from one that
    lists `controller.restart`, false from one that lists
    `controller.unsupervised`, null from one that lists neither (releases
    older than both, whose owner may still ask)."""
    features = controller.features or []
    if RESTART_FEATURE in features:
        return True
    if UNSUPERVISED_FEATURE in features:
        return False
    return None


def supports_isolated_skills(controller: AgentController | None) -> bool:
    """Whether the controller delivers isolated multi-file skills per session
    rather than writing into `<cwd>/.switch/skills`."""
    return controller is not None and ISOLATED_SKILLS_FEATURE in (
        controller.features or []
    )


def supports_room_skills(controller: AgentController | None) -> bool:
    """Whether the controller puts an agent's room skills on disk for its
    sessions in each room, from the index's `rooms` map: it reports
    `skills.rooms`, which it sends only beside `skills.pieces`."""
    return supports_skill_pieces(controller) and ROOM_SKILLS_FEATURE in (
        controller.features or []  # type: ignore[union-attr]
    )


def supports_skill_pieces(controller: AgentController | None) -> bool:
    """Whether the controller takes an agent's skills as an index of pieces it
    downloads by digest (`skill_delivery.build_skill_index`), rather than
    inline bodies in its assignment."""
    return controller is not None and SKILL_PIECES_FEATURE in (
        controller.features or []
    )


def takes_compact_at_tokens(controller: AgentController) -> bool:
    """Whether the controller takes `compactAtTokens` in an agent's advanced
    configuration: one that reports
    `COMPACT_AT_TOKENS_MIN_CONTROLLER_VERSION` or newer. One that reports no
    version, or one that can't be compared, is taken to be older: leaving the
    setting out only loses early compaction, where sending it to a controller
    that refuses it stops the agent."""
    if controller.version is None:
        return False
    order = compare_release_versions(
        controller.version, COMPACT_AT_TOKENS_MIN_CONTROLLER_VERSION
    )
    return order is not None and order >= 0


def public_key_view(controller: AgentController) -> dict[str, str] | None:
    """The key the owner's client seals this machine's provider logins to,
    with the id a sealed login names it by; null for one that has none."""
    if controller.public_key is None:
        return None
    return {**controller.public_key, "key_id": key_id(controller.public_key["key"])}


def sealed_login_view(row: SealedProviderLogin) -> dict[str, Any]:
    """What the owner sees of a sealed login: never the ciphertext."""
    return {
        "provider": row.provider,
        "revision": row.revision,
        "key_id": row.sealed["key_id"],
        "updated_at": wire_time(row.updated_at),
    }


def agent_status_from(
    controller: AgentController | None, agent_id: str
) -> dict[str, Any] | None:
    """The agent's entry in its controller's last status report, if there is
    one. `directory` is always present: null when the controller has not
    resolved one or predates the field."""
    if controller is None or controller.status is None:
        return None
    agents = controller.status.get("agents")
    for entry in agents if isinstance(agents, list) else []:
        if isinstance(entry, dict) and entry.get("agent_id") == agent_id:
            return {**entry, "directory": entry.get("directory")}
    return None


def managed_agent_view(
    row: AgentDefinitionRow,
    agent: Agent,
    controller: AgentController | None,
    controller_state: str | None,
    template: dict[str, Any] | None,
    *,
    inline_skills_bytes: int = 0,
) -> dict[str, Any]:
    """`template` is the template that created the agent, as its install
    records it ({id, key, revision}), or None for one no template run the
    server vouches for created. `inline_skills_bytes` is what its skills take
    inline, for a controller that takes them only that way."""
    status = agent_status_from(controller, agent.id)
    built_in = definition_skills(row.definition)
    skills_note = (
        skill_list_note(
            status,
            device_skill_problems(status),
            built_in={str(s["name"]) for s in built_in},
            takes_pieces=supports_skill_pieces(controller),
            inline_bytes=inline_skills_bytes + definition_skills_bytes(built_in),
        )
        if supports_isolated_skills(controller)
        else None
    )
    return {
        "agent_id": agent.id,
        "name": agent.name,
        "display_name": agent.display_name,
        "icon_url": agent.icon_url,
        "description": agent.description,
        "controller_id": row.controller_id,
        "controller_name": controller.name if controller is not None else None,
        "controller_kind": controller.kind if controller is not None else None,
        "controller_state": controller_state,
        "controller_supports_skills": supports_isolated_skills(controller),
        "desired_state": row.desired_state,
        "revision": row.revision,
        "definition": stored_definition(row.definition),
        "status": status,
        # What its device says of its skills as a whole
        # (`skill_delivery.SkillDeviceNote`), or null.
        "skills_note": skills_note,
        "template": template,
        "created_at": wire_time(row.created_at),
        "updated_at": wire_time(row.updated_at),
    }
