import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from switch_core.box_cluster import box_cluster_on
from switch_core.secret_files import mounted_for_cores_group

logger = logging.getLogger(__name__)

# What a caller this server doesn't offer cloud machines to is told: the same
# words for a workspace or an account off its list, so no answer says which.
NOT_AVAILABLE = "This server does not support cloud agents."

# The longest an operator-bearer overlap may be set ahead: a rotation's previous bearer, or the move-over's
# acceptance of the controller bearer on the operator routes. One forgotten
# overlap closes itself within a day at most.
OPERATOR_OVERLAP_MAX = timedelta(hours=24)

OPEN_TO_ALL_WARNING = (
    "Cloud machines are open to every workspace and account: neither "
    "allowed_tenant_ids nor allowed_user_ids narrows who may use them in the "
    "hosted controller config."
)
# An unset cloud-machine list admits nobody to a box: said once at start, so
# a server knows why nobody can claim one.
CLOSED_BY_DEFAULT_WARNING = (
    "Hosted agents are on and {lists} unset in the hosted controller config, "
    "so nobody can get a cloud box (existing v1 machines keep serving their "
    'owners). Name the workspaces and accounts, or set "*" to open them to '
    "everyone."
)

# The shortest bearer the config takes.
MIN_BEARER_LENGTH = 32

# The explicit "everyone" for a cloud-machine list (`allowed_tenant_ids`,
# `allowed_user_ids`), alone in it: `"*"` or `["*"]`.
EVERYONE = "*"


class HostedControllerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The workspaces whose members may use cloud machines, or "*" for every
    # one. Null means none: closed until a server says who
    # (`machines_tenant_allowed`).
    allowed_tenant_ids: list[Annotated[str, Field(min_length=1)]] | None
    # Within those workspaces, the accounts (user ids) that may, or "*" for
    # every account; null (or left out) as for the workspaces.
    allowed_user_ids: list[Annotated[str, Field(min_length=1)]] | None = None
    # The workspaces that may use agent management at all (/v1/management,
    # /v1/controllers and /gateway/management); null (or left out) for every
    # one. Separate from the cloud-machine lists: setting it shuts
    # every other workspace's own computers out too.
    management_tenant_ids: list[Annotated[str, Field(min_length=1)]] | None = None
    token: SecretStr = Field(min_length=32)
    # The box provisioner's own credential, a separate identity from the
    # controller's `token` (one of three identities). Accepted only on the
    # provisioner's two routes; unset, no provisioner can claim anything.
    provisioner_token: SecretStr | None = Field(default=None, min_length=32)
    # The operator API's own credential: the
    # in-cluster restart and drain workers list operator actions and report
    # their steps with it, and nothing else accepts it. Unset, those two
    # routes refuse every call.
    operator_token: SecretStr | None = Field(default=None, min_length=32)
    # A rotation's overlap: the old operator bearer, accepted on the same two
    # routes only until `operator_token_previous_until` (UTC), then refused
    # whether or not it's still here. Both or neither.
    operator_token_previous: SecretStr | None = Field(default=None, min_length=32)
    operator_token_previous_until: datetime | None = None
    # The warm pool's reaper: its own bearer, accepted only
    # on the two reaper routes (`/hosted-provisioner/pool/retiring` and
    # `…/pool/{id}/gone`). Unset, those routes refuse every call.
    reaper_token: SecretStr | None = Field(default=None, min_length=32)
    # Box removal's remover: its own bearer, separate from
    # the reaper's, accepted only on the remover's two routes
    # (`/hosted-provisioner/removals/{id}` and `…/removals/listed`). Unset,
    # those routes refuse every call.
    remover_token: SecretStr | None = Field(default=None, min_length=32)
    # The network reporter beside the box cluster's squid (hosted agents v2):
    # its own bearer, accepted only on `/hosted-network/report`. Unset, that
    # route refuses every call.
    network_report_token: SecretStr | None = Field(default=None, min_length=32)
    # The same reporter's second bearer, for threat-list hits alone: accepted
    # only on `/hosted-network/threat`, which operator-suspends the box's owner
    # and stops the box. Separate from `network_report_token`, which only ever
    # writes log lines, so the credential that can shut a person out is held
    # and rotated on its own. Unset, that route refuses every call.
    egress_threat_token: SecretStr | None = Field(default=None, min_length=32)
    # The move-over from the controller bearer: until this time (UTC) the two
    # operator routes also take the controller's `token`. Only with
    # `operator_token` set.
    operator_routes_accept_controller_until: datetime | None = None
    # The box workers' own bearer (scaler, cluster watch, restart and drain
    # workers), separate from v1's controller `token`. Accepted on every
    # controller route; the box-only ones (`/pool`, `/cluster`) take nothing
    # else once `box_routes_accept_controller_until` has passed.
    box_controller_token: SecretStr | None = Field(default=None, min_length=32)
    # The move-over from `token` on the box-only controller routes: until this
    # time (UTC) they also take it. Only with `box_controller_token` set.
    box_routes_accept_controller_until: datetime | None = None
    # The cluster's service-account token issuer (its OIDC issuer URL), whose
    # keys sign the token a box proves its pod with at enrollment
    # (`management.box_identity`). Unset, no proof can be verified: a box
    # with none still enrolls until `box_identity_required_after`, and a box
    # with one is refused.
    box_identity_issuer: str | None = None
    # The move-over to that proof: until this time (UTC) a box may still
    # enroll without one, exactly as before, warned and counted. Unset, proof
    # is required once the issuer is set.
    box_identity_required_after: datetime | None = None
    agent_api_endpoint: str

    @field_validator("provisioner_token", mode="before")
    @classmethod
    def unusable_provisioner_token_is_none(cls, value: object) -> object:
        """An empty, short or non-text provisioner token names no box cluster: hosted
        agents stay off, said once, and Core still starts. A typo in this one
        key never stops the server."""
        if value is not None and (
            not isinstance(value, str) or len(value.strip()) < MIN_BEARER_LENGTH
        ):
            logger.warning(
                "provisioner_token in the hosted controller config is empty, not "
                "text or shorter than %d characters, so no box cluster is "
                "configured and hosted agents are off.",
                MIN_BEARER_LENGTH,
            )
            return None
        return value

    @model_validator(mode="before")
    @classmethod
    def everyone_alone(cls, data: object) -> object:
        """For a config that names a box operator, `"*"` is the explicit
        everyone, as itself or alone in a cloud-machine list; beside names it
        would hide a mistake, so it's refused. Any other config's lists load
        exactly as before boxes, where `"*"` was just a name. Decided from the
        file itself: it loads before the server records whether it has a box
        cluster."""
        if not isinstance(data, dict) or not _names_box_operator(
            data.get("provisioner_token")
        ):
            return data
        data = dict(data)
        for key in ("allowed_tenant_ids", "allowed_user_ids"):
            value = data.get(key)
            if value == EVERYONE:
                data[key] = [EVERYONE]
            elif isinstance(value, list) and EVERYONE in value and len(value) > 1:
                raise ValueError(f'{key}: "*" means everyone, so it must stand alone')
        return data

    @model_validator(mode="after")
    def separate_identities(self) -> "HostedControllerSettings":
        if (
            self.provisioner_token is not None
            and self.provisioner_token.get_secret_value()
            == self.token.get_secret_value()
        ):
            raise ValueError(
                "provisioner_token must differ from token: the provisioner and "
                "the controller are separate identities"
            )
        named = [
            (name, value.get_secret_value())
            for name, value in (
                ("token", self.token),
                ("provisioner_token", self.provisioner_token),
                ("operator_token", self.operator_token),
                ("operator_token_previous", self.operator_token_previous),
                ("reaper_token", self.reaper_token),
                ("remover_token", self.remover_token),
                ("network_report_token", self.network_report_token),
                ("egress_threat_token", self.egress_threat_token),
                ("box_controller_token", self.box_controller_token),
            )
            if value is not None
        ]
        for i, (first, a) in enumerate(named):
            for second, b in named[i + 1 :]:
                if a == b:
                    raise ValueError(
                        f"{second} must differ from {first}: each bearer is a "
                        "separate identity"
                    )
        return self

    @model_validator(mode="after")
    def bounded_operator_overlaps(self) -> "HostedControllerSettings":
        if (self.operator_token_previous is None) != (
            self.operator_token_previous_until is None
        ):
            raise ValueError(
                "operator_token_previous and operator_token_previous_until are "
                "set together or not at all"
            )
        if (
            self.operator_routes_accept_controller_until is not None
            and self.operator_token is None
        ):
            raise ValueError(
                "operator_routes_accept_controller_until needs operator_token"
            )
        if self.operator_token_previous is not None and self.operator_token is None:
            raise ValueError("operator_token_previous needs operator_token")
        if (
            self.box_routes_accept_controller_until is not None
            and self.box_controller_token is None
        ):
            raise ValueError(
                "box_routes_accept_controller_until needs box_controller_token"
            )
        if (
            self.box_identity_required_after is not None
            and self.box_identity_required_after.tzinfo is None
        ):
            raise ValueError("box_identity_required_after must carry a UTC offset")
        latest = datetime.now(UTC) + OPERATOR_OVERLAP_MAX
        for name in (
            "operator_token_previous_until",
            "operator_routes_accept_controller_until",
            "box_routes_accept_controller_until",
        ):
            until = getattr(self, name)
            if until is None:
                continue
            if until.tzinfo is None:
                raise ValueError(f"{name} must carry a UTC offset")
            if until > latest:
                raise ValueError(f"{name} may be at most 24 hours ahead")
        return self

    @field_validator("box_identity_issuer")
    @classmethod
    def https_issuer(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.query or url.fragment:
            raise ValueError("box_identity_issuer must be an HTTPS issuer URL")
        return value

    @field_validator("agent_api_endpoint")
    @classmethod
    def https_endpoint(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Cloud agents require an HTTPS agent API endpoint.")
        return value.rstrip("/")


def _names_box_operator(token: object) -> bool:
    """A provisioner token the config would keep (`unusable_provisioner_token_is_none`)."""
    return isinstance(token, str) and len(token.strip()) >= MIN_BEARER_LENGTH


def _admits(ids: list[str] | None, member: str, *, for_v1: bool) -> bool:
    """The cloud-machine list rule. Without a box cluster, exactly as before
    boxes: unset admits everyone and a list whom it names (`"*"` is just a
    name). With one: `"*"` admits everyone and a list whom it names; unset
    admits nobody to a box, and everyone to their existing v1 machine, as it
    did before boxes, so a server's v1 users aren't shut out when it gains a
    box cluster."""
    if not box_cluster_on():
        return ids is None or member in ids
    if ids is None:
        return for_v1
    return EVERYONE in ids or member in ids


def machines_tenant_allowed(
    settings: HostedControllerSettings, tenant_id: str, *, for_v1: bool
) -> bool:
    """Whether `allowed_tenant_ids` admits the workspace to cloud machines:
    to the person's existing v1 machine (`for_v1`), or to a box."""
    return _admits(settings.allowed_tenant_ids, tenant_id, for_v1=for_v1)


def machines_user_allowed(
    settings: HostedControllerSettings, user_id: str, *, for_v1: bool
) -> bool:
    """Whether `allowed_user_ids` admits the account to cloud machines: to its
    existing v1 machine (`for_v1`), or to a box."""
    return _admits(settings.allowed_user_ids, user_id, for_v1=for_v1)


def open_to_all(settings: HostedControllerSettings | None, capacity: int) -> bool:
    """Whether this server lets anyone at all claim a cloud machine: it can
    run them, and neither list narrows who may (`_admits`). Not wrong in
    itself, but worth saying out loud."""
    return (
        settings is not None
        and capacity > 0
        and _everyone(settings.allowed_tenant_ids)
        and _everyone(settings.allowed_user_ids)
    )


def _everyone(ids: list[str] | None) -> bool:
    """With a box cluster, `"*"`; without one, unset, as before boxes."""
    return ids == [EVERYONE] if box_cluster_on() else ids is None


def warn_if_open_to_all(
    settings: HostedControllerSettings | None, capacity: int
) -> bool:
    """Logs one WARN at start when `open_to_all`, and, with a box cluster, one
    when an unset list shuts everyone out of boxes; returns whether it warned
    that it's open to all."""
    if settings is not None and capacity > 0 and box_cluster_on():
        unset = [
            name
            for name in ("allowed_tenant_ids", "allowed_user_ids")
            if getattr(settings, name) is None
        ]
        if unset:
            logger.warning(
                CLOSED_BY_DEFAULT_WARNING.format(
                    lists=" and ".join(unset) + (" are" if len(unset) > 1 else " is")
                )
            )
    if not open_to_all(settings, capacity):
        return False
    logger.warning(OPEN_TO_ALL_WARNING)
    return True


PER_WORKSPACE_UNSET_WARNING = (
    "HOSTED_LAUNCH_CAPACITY_PER_WORKSPACE is 0, so one workspace may take every "
    "cloud machine on this server. Set it before this server serves more than "
    "one workspace."
)


def warn_if_no_per_workspace_limit(capacity: int, per_workspace: int) -> bool:
    """Logs one WARN at start when this server can run machines with no
    per-workspace limit; returns whether it did."""
    if capacity <= 0 or per_workspace > 0:
        return False
    logger.warning(PER_WORKSPACE_UNSET_WARNING)
    return True


def load_hosted_settings(path: str | None) -> HostedControllerSettings | None:
    """The hosted controller config at `HOSTED_CONTROLLER_CONFIG_PATH`, or None
    when the server has none."""
    if not path:
        return None
    settings = HostedControllerSettings.model_validate_json(Path(path).read_text())
    holds = [
        name
        for name in (
            "provisioner_token",
            "operator_token",
            "operator_token_previous",
            "reaper_token",
            "remover_token",
            "network_report_token",
            "egress_threat_token",
            "box_controller_token",
        )
        if getattr(settings, name) is not None
    ]
    if (
        holds
        and (st := Path(path).stat()).st_mode & 0o077
        and not mounted_for_cores_group(st)
    ):
        # Box provisioning and the operator bearer: a file holding the
        # provisioner's or the operator's bearer is Core's alone. Only checked
        # when it holds one, so an existing config isn't refused for a
        # credential it doesn't carry.
        raise ValueError(
            "HOSTED_CONTROLLER_CONFIG_PATH holds the provisioner's or the operator's "
            "credential, so it must be readable by Core's user only (0400 or 0600, "
            "or a mounted Secret readable by Core's group alone)."
        )
    return settings


def log_operator_overlaps(
    settings: HostedControllerSettings | None, now: datetime | None = None
) -> list[str]:
    """At start: one INFO per open bearer overlap (the operator API's, and the
    box routes' move-over from the controller's `token`), with its end, and
    one WARN per lapsed one still in the config, so platform tidies it. Never
    a bearer. Returns the overlap names it logged, for tests."""
    if settings is None:
        return []
    moment = now or datetime.now(UTC)
    logged = []
    for name, until in (
        ("operator_token_previous_until", settings.operator_token_previous_until),
        (
            "operator_routes_accept_controller_until",
            settings.operator_routes_accept_controller_until,
        ),
        (
            "box_routes_accept_controller_until",
            settings.box_routes_accept_controller_until,
        ),
    ):
        if until is None:
            continue
        if until > moment:
            logger.info(
                "Operator bearer overlap open until %s (%s)", until.isoformat(), name
            )
        else:
            logger.warning(
                "Operator bearer overlap lapsed at %s and is refused; remove %s "
                "from the hosted controller config",
                until.isoformat(),
                name,
            )
        logged.append(name)
    return logged


def tenant_allowed(tenant_ids: list[str] | None, tenant_id: str) -> bool:
    """The one workspace rule, for every list of workspaces in this file: a
    workspace is allowed when the list is unset (as today) or names it."""
    return tenant_ids is None or tenant_id in tenant_ids
