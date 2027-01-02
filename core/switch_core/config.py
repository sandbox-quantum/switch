import logging
import os
import re
import ssl
import uuid
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import (
    AliasChoices,
    AwareDatetime,
    BaseModel,
    Field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from switch_core.apps.apps_address import check_apps_url
from switch_core.apps.object_storage import (
    SINGLE_PUT_MAX_BYTES,
    ObjectStoreSettings,
)
from switch_core.bridges.collaboration.inbound_limits import (
    DEFAULT_DOWNLOADS_AT_ONCE,
    DEFAULT_FILES_PER_MESSAGE,
)
from switch_core.bridges.collaboration.slack.api_base import is_loopback_host
from switch_core.decision.routing import RoutingMode
from switch_core.feature_flags import (
    ALWAYS_ON_FEATURE_FLAGS,
    FLAG_REQUIRES,
    FOLLOWING_FEATURE_FLAGS,
    HOSTED_AGENTS,
    HOSTED_AWAKE_BUDGETS,
    KNOWN_FEATURE_FLAGS,
    SWITCH_CLOUD,
)
from switch_core.gateway.origin_check import check_extra_origin
from switch_core.keys import Keyring
from switch_core.outbound import OutboundPolicy
from switch_core.piece_digests import (
    DEFAULT_MAX_ENTRIES as PIECE_DIGEST_CACHE_DEFAULT_ENTRIES,
)
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS, SkillLimits
from switch_core.skill_storage import (
    DEFAULT_SKILL_S3_CACHE_MAX_BYTES,
    SkillStorageSettings,
)

DeploymentKind = Literal["switch_cloud", "managed_by_console", "self_hosted"]

# The modes DECISION_DEFAULT_ROUTING accepts (`decision/routing.DEFAULT_MODES`).
DefaultRoutingSetting = Literal["auto_route", "follow_ups", "mentions_only"]

# A Postgres time value: a bare count of milliseconds, or a count with a unit.
_PG_INTERVAL_RE = re.compile(r"^\d+\s*(us|ms|s|min|h|d)?$")

# An unquoted Postgres identifier, and a conservative one: real role names are
# always this shape in practice, so anything outside it is a misconfiguration
# worth catching at startup rather than at the first `GRANT`. The 63-character
# cap matches Postgres's own `NAMEDATALEN` limit.
_DB_ROLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
# The longest short name a Teams app manifest takes.
_TEAMS_APP_SHORT_NAME_LIMIT = 30
# A Microsoft partner ID: digits, and a Teams manifest takes at most 10.
_TEAMS_APP_PARTNER_ID_RE = re.compile(r"[0-9]{1,10}")
# Room in an upload's body for its caption (64 Ki characters at most, four
# bytes each), its other form fields and each part's headers and boundary.
UPLOAD_FORM_OVERHEAD_BYTES = 1024 * 1024


def _require_rsa_private_key(name: str, pem: str) -> rsa.RSAPrivateKey:
    """Parse an RSA private key from a setting, or say which setting is wrong.

    RSA because both of the Teams app's keypairs are used where Microsoft only
    takes RSA: Graph wraps a notification's key with RSA-OAEP, and the
    certificate credential is checked against an RSA signature.
    """
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError) as error:
        raise ValueError(
            f"{name} is not an unencrypted PEM private key: {error}"
        ) from error
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError(f"{name} must be an RSA key, got {type(key).__name__}.")
    return key


def _require_matching_keypair(
    certificate_name: str, certificate_pem: str, key_name: str, key_pem: str
) -> None:
    """Refuse a certificate paired with a key that is not its own.

    The mismatch is otherwise silent until it matters: Microsoft rejects every
    token request signed with the wrong key, or Graph encrypts every captured
    message to a key Switch does not hold.
    """
    try:
        certificate = x509.load_pem_x509_certificate(certificate_pem.encode())
    except ValueError as error:
        raise ValueError(
            f"{certificate_name} is not a PEM certificate: {error}"
        ) from error
    key = _require_rsa_private_key(key_name, key_pem)
    public = serialization.PublicFormat.SubjectPublicKeyInfo
    if certificate.public_key().public_bytes(
        serialization.Encoding.DER, public
    ) != key.public_key().public_bytes(serialization.Encoding.DER, public):
        raise ValueError(
            f"{certificate_name} and {key_name} are not a pair: the key does "
            "not match the certificate's public key."
        )


# A connection catalog slug (`connections/loader.py`, SLUG_PATTERN).
_SERVICE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# Where a service's sign-ins come back (`connections/loader.py`, RedirectMode).
_RedirectMode = Literal["loopback", "core"]

# The version shape the controller's package script accepts: a release's
# x.y.z, or a dev build's x.y.z-<prerelease> (0.31.1-dev.412.gabc1234).
_CONTROLLER_RELEASE_VERSION_RE = re.compile(
    r"\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?",
    # ASCII digits only, as the controller's own pattern reads them.
    re.ASCII,
)
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ControllerRelease:
    """The agent controller package every controller is told to run."""

    version: str
    url: str
    sha256: str


ReleaseLine = Literal["stable", "prerelease"]


def _identifier_order(a: str, b: str) -> int:
    """Semver precedence of two prerelease identifiers: numeric ones by value
    and below alphanumeric ones, alphanumeric ones in ASCII order."""
    numeric_a, numeric_b = a.isdigit(), b.isdigit()
    if numeric_a and numeric_b:
        return (int(a) > int(b)) - (int(a) < int(b))
    if numeric_a != numeric_b:
        return -1 if numeric_a else 1
    return (a > b) - (a < b)


def compare_release_versions(a: str, b: str) -> int | None:
    """How controller version `a` ranks against `b` by semver precedence:
    negative when older, zero when the same release, positive when newer.
    None when either is not `x.y.z` or `x.y.z-<prerelease>`. Mirrors the
    controller's `compareVersions` (`update.ts`); both read the shared vectors
    in `properties/contracts/controller-release-vectors.json`."""
    if not (
        _CONTROLLER_RELEASE_VERSION_RE.fullmatch(a)
        and _CONTROLLER_RELEASE_VERSION_RE.fullmatch(b)
    ):
        return None
    core_a, _, pre_a = a.partition("-")
    core_b, _, pre_b = b.partition("-")
    numbers_a = [int(part) for part in core_a.split(".")]
    numbers_b = [int(part) for part in core_b.split(".")]
    if numbers_a != numbers_b:
        return -1 if numbers_a < numbers_b else 1
    if not pre_a or not pre_b:
        # A release ranks above its own prereleases.
        return (not pre_a) - (not pre_b)
    ids_a, ids_b = pre_a.split("."), pre_b.split(".")
    for x, y in zip(ids_a, ids_b, strict=False):
        order = _identifier_order(x, y)
        if order:
            return order
    return (len(ids_a) > len(ids_b)) - (len(ids_a) < len(ids_b))


def release_line(version: str | None) -> ReleaseLine | None:
    """Which line a controller version is on: a release's `x.y.z` is stable,
    a dev build's `x.y.z-<prerelease>` is not. None for no version, or one in
    neither shape.

    The lines don't mix: dev builds made after 0.33.4 are `0.33.4-dev.N`, which
    semver ranks below 0.33.4 although they are newer code, so a controller is
    only ever named a release on its own line."""
    if version is None or not _CONTROLLER_RELEASE_VERSION_RE.fullmatch(version):
        return None
    return "prerelease" if "-" in version else "stable"


# Authorization parameters a login option may not set: the gateway's OIDC
# client owns them, and letting configuration replace one would break the
# flow or its protections.
_RESERVED_OIDC_PARAMS = frozenset(
    {
        "client_id",
        "redirect_uri",
        "response_type",
        "response_mode",
        "scope",
        "state",
        "nonce",
        "code_challenge",
        "code_challenge_method",
    }
)


# Where identities that sign in through WorkOS AuthKit are kept
# (`oidc_identities.iss`). Not the token's `iss`, which names the default
# application's client and changes when an environment adds a custom auth
# domain: a WorkOS user id is unique across WorkOS, so one fixed name keys
# them for good.
# Switch Trust's public web app and API (`SwitchConfig.trust_app_url` and
# `SwitchConfig.trust_api_url`'s defaults).
PUBLIC_TRUST_APP_URL = "https://app.switchagents.ai"
PUBLIC_TRUST_API_URL = "https://api.switchagents.ai"

WORKOS_IDENTITY_ISSUER = "https://api.workos.com/user_management"


class HostedBoxUpdate(BaseModel):
    """The box image update now rolling out, as `HOSTED_BOX_UPDATE` (JSON):
    the operator's target `image` (pinned by digest), how urgently a box
    that never goes quiet is made to take it (`critical` at once, `high`
    within 4 hours, `low` within 2 days), and when it was published, which
    that counts from (`visibility/box_updates.py`). Set beside the
    operator's own `image`; it applies to that image only."""

    image: str = Field(pattern=r"^[^\s@]+@sha256:[0-9a-f]{64}$")
    urgency: Literal["critical", "high", "low"]
    published_at: AwareDatetime


class OidcLoginOption(BaseModel):
    """One sign-in button for the gateway's OIDC provider: what it is called,
    and the extra authorization parameters that send the person straight to
    one way of signing in there (WorkOS: `{"provider": "GoogleOAuth"}`)."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    label: str = Field(min_length=1, max_length=40)
    params: dict[str, str] = {}

    @model_validator(mode="after")
    def _no_reserved_params(self) -> "OidcLoginOption":
        reserved = sorted(set(self.params) & _RESERVED_OIDC_PARAMS)
        if reserved:
            raise ValueError(
                f"login option {self.id!r} may not set {', '.join(reserved)}: "
                "the gateway's OIDC client sets those"
            )
        return self


class SwitchConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", populate_by_name=True)

    db_host: str
    db_port: str
    db_user: str
    db_password: str
    db_name: str

    # The schema owner, used for exactly two things and never to serve a
    # request: running Alembic, and re-issuing the runtime role's grants right
    # after it, so a table a migration has just added is readable by the role
    # that is about to need it.
    #
    # `DB_USER` above is the *runtime* role, the one the row-level-security
    # policies apply to. It deliberately owns nothing and can create nothing,
    # so it cannot run a migration — that is what it is for, not an oversight
    # — and granting it schema rights so that boot-time migrations keep
    # working would hand back the ownership exemption the policies rely on it
    # not having.
    #
    # Boot always runs `alembic upgrade head`, unconditionally, whether or not
    # this is set — that is `main()`'s job, not this setting's. What this
    # setting decides is which connection that migration (and the runtime
    # role's grant re-issue right after it) runs on: `migrations/env.py` uses
    # the owner connection where one is configured here, and falls back to the
    # runtime connection where none is. That fallback is what keeps `alembic`
    # on the command line working against a scratch database a developer
    # points it at, where the two roles are the same one. For a deployment
    # that has moved DB_USER to a genuinely restricted runtime role without
    # also setting this, the same fallback is what makes the failure loud: the
    # runtime role cannot issue DDL, so the migration fails immediately with a
    # permission error naming the statement it could not run, rather than
    # boot silently skipping the migration or half-applying it.
    db_owner_user: str | None = None
    db_owner_password: str | None = None

    # Apply migrations and re-issue grants at boot. Turn off where a separate
    # step runs `switch-migrate` as the owner before the server starts (the
    # Helm chart's init container), so the serving process never holds the
    # owner's password. Boot then only checks the schema is at head.
    db_migrate_on_boot: bool = True

    # Refuse to serve when the runtime connection is not actually subject to
    # the policies — a superuser, a `BYPASSRLS` role, or the owner of the
    # scoped tables. On by default because the failure it catches is silent: a
    # Switch that believes it is isolating tenants and is not looks exactly
    # like one that is, right up until a second customer reads the first's
    # rooms.
    #
    # Set false only for a single-tenant deployment that has not created its
    # runtime role yet. Boot then logs at `error` on every start, because that
    # is a deployment with no tenant isolation in it. It keeps to one
    # workspace: refused with open sign-up, refused at boot once more than one
    # is stored, and no workspace can be created while it runs.
    db_require_restricted_role: bool = True

    # The server half of every member's `@localpart:server` id. Not a
    # server address — nothing is contacted at it — but the ids are stable
    # public handles, so the shape outlives the homeserver that chose it.
    # Read from ID_SERVER_NAME; MATRIX_SERVER_NAME, its name until the
    # lexicon refactor, is still accepted for one release so deployments
    # and the Console's managed servers keep starting (deprecated).
    id_server_name: str = Field(
        validation_alias=AliasChoices("id_server_name", "matrix_server_name")
    )
    agent_registration_token: str

    # The server's master keys, `<id>:<secret>` comma-separated, current
    # first. Every signing and encryption key is derived from these, one per
    # purpose; older entries only open what they encrypted or signed. See
    # `keys.py` and docs/old/key-rotation.md.
    secret_keys: str
    # Legacy: the one secret everything used before SECRET_KEYS. Set, it opens
    # stored values and verifies sessions and signatures made with it; boot
    # re-encrypts those values under the current key. Remove it once that has
    # run and whatever it signed may stop working.
    jwt_secret_key: str | None = None

    # Private hosts Switch may reach at a URL a tenant or agent supplied (a
    # Mattermost server, an agent icon): comma-separated
    # hostnames and CIDRs. Anything else that is not a public address is
    # refused. Link-local and metadata addresses are refused even when listed.
    # See `outbound.py`.
    outbound_allowed_private_hosts: str = ""

    # Feature flags that are on for this deployment: comma-separated keys from
    # `feature_flags.KNOWN_FEATURE_FLAGS`. Every other flag is off, except the
    # `ALWAYS_ON_FEATURE_FLAGS`, and each of the `FOLLOWING_FEATURE_FLAGS` is
    # whatever the flag it follows is. Fixed for the life of the process; an unknown
    # key is a startup error rather than a silently ignored typo.
    feature_flags_enabled: str = ""
    # Set by Switch Console on a server it runs for someone (MANAGED_BY_CONSOLE),
    # so an agent can tell them apart from Switch Cloud and a self-hosted server.
    managed_by_console: bool = False

    # Follow the conversation (`delivery/conversation.py`): how long after an
    # agent's answer a person's next channel message still counts as a
    # follow-up to it.
    follow_the_conversation_window_seconds: int = Field(default=300, ge=1, le=3600)

    # How far one message reaches (`delivery/router.py`). The most agents one
    # message may name, roles and aliases counted by the agents they reach:
    # each is a copy, its decision inside the writer's transaction and a model
    # turn. And how many messages in a row agents may name one another in a
    # room with no person writing between them: past it, an agent's message
    # that names an agent is refused until a person writes there. 0 turns
    # that bound off, and is the default: a crew of agents working a queue
    # hands work on for hours with no person writing, and a bound would stop
    # it silently. An operator who sees loops sets one.
    message_max_addressed_agents: int = Field(default=20, ge=1)
    agent_turns_without_person: int = Field(default=0, ge=0)

    # Decision routing (`delivery/decision.py`): the decision service
    # Switch asks who should answer a message no rule delivered to anyone
    # (`POST {DECISION_ENDPOINT_URL}`). Every workspace uses it, and the model
    # behind it is that service's configuration, unless (self-hosted servers
    # only, not `switch_cloud`) a workspace set its own endpoint in Switch
    # Console (`decision_settings`); with neither, auto-route is unavailable
    # in that workspace and no message is sent anywhere. The key, when set, is
    # sent as a bearer token. The timeout applies to every workspace's
    # service. Its default, 7 s, is the server's decision service's own
    # deadline (`DECISION_DEADLINE_S`, 6 s) plus about a second for the queue
    # and the network, so Switch never gives up on an answer the service is
    # still allowed to give.
    decision_endpoint_url: str | None = None
    decision_api_key: str | None = None
    decision_timeout_seconds: float = 7.0
    # The breaker in front of the decision service (`decision/gate.py`): after
    # this many decisions in a row get no usable answer from the server's
    # decision service, this process stops asking for this many seconds, and
    # auto-route rooms follow the follow-up rules meanwhile, with no notice.
    decision_breaker_failures: int = Field(default=5, ge=1, le=1000)
    decision_breaker_cooloff_s: float = Field(default=300.0, gt=0, le=86400)
    # The routing mode of a room that has not chosen one (`!routing`) in a
    # workspace that has no default of its own (`decision/routing.py`):
    # `auto_route`, `follow_ups` or `mentions_only`. Unset, `auto_route` where
    # DECISION_ENDPOINT_URL is set and `follow_ups` where it is not. Read
    # through `default_routing`.
    decision_default_routing: DefaultRoutingSetting | None = None
    # Deprecated, replaced by DECISION_DEFAULT_ROUTING: false, with that unset,
    # makes the server's default `follow_ups`.
    decision_auto_route_default_on: bool | None = None
    # A message still waiting for a decision after this long (a restart, a
    # long outage) is dropped and logged rather than answered late.
    decision_pending_max_age_seconds: int = Field(default=120, ge=1, le=3600)
    # How many tenants' waiting decisions each process's sweep settles at
    # once, so one tenant with a slow backend does not hold up the others.
    decision_sweep_concurrency: int = Field(default=4, ge=1, le=64)

    @field_validator(
        "decision_endpoint_url",
        "decision_api_key",
        "decision_default_routing",
        "gateway_signup_refused_header",
        "gateway_public_url",
        "messaging_public_url",
        mode="before",
    )
    @classmethod
    def _blank_setting_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # Gateway admin seed. The password is the seeded admin's password-login
    # credential, so it is required only while password login is on; without
    # it the admin is seeded with no password and signs in through OIDC.
    gateway_admin_email: str
    gateway_admin_password: str | None = None

    # OIDC (optional — enables OAuth token validation on the MCP server).
    # The audience is required with the issuer: without it, a token the same
    # IdP minted for any other application would be accepted here.
    oauth_issuer_url: str | None = None
    oauth_audience: str | None = None
    oauth_verify_issuer: bool = True

    # Gateway OIDC login (optional — bring-your-own identity provider for the
    # gateway browser login, e.g. Okta). Distinct from the agent oauth_*
    # settings above, which gate the MCP/agent bridge and may point at a
    # different IdP. Active only when issuer + client id + secret + scopes
    # are all set; the provider's endpoints are read from OIDC discovery.
    gateway_oidc_issuer_url: str | None = None
    gateway_oidc_client_id: str | None = None
    gateway_oidc_client_secret: str | None = None
    # Must include "openid": authlib omits the scope parameter entirely when
    # this is unset, so the provider applies its own default scope, which may
    # not include "openid" — the provider then issues no id_token, and the
    # callback falls back to the provider's userinfo endpoint, which may not
    # answer.
    gateway_oidc_scopes: str | None = None
    gateway_oidc_provider_label: str | None = None
    # The sign-in buttons offered for that provider, as JSON
    # (`GATEWAY_OIDC_LOGIN_OPTIONS='[{"id": "google", "label": "Google",
    # "params": {"provider": "GoogleOAuth"}}]'`). Each sends its `params` with
    # the authorization request, so a provider that understands them (WorkOS's
    # `provider`) goes straight to that way of signing in. Empty: one button,
    # labelled by `gateway_oidc_provider_label`.
    gateway_oidc_login_options: list[OidcLoginOption] = []
    # Absolute callback URL registered with the IdP. Must exactly match the
    # provider registration, e.g.
    # https://switch-gateway.<tailnet>.ts.net/gateway/auth/oidc/callback
    gateway_oidc_redirect_url: str | None = None
    # JIT provisioning trusts the email claim, so by default a login is refused
    # unless the IdP asserts `email_verified`. That guards against an IdP where
    # a user can self-assert an address. It also rejects every user of an IdP
    # that never emits the claim as true — Okta's org authorization server only
    # sets it for users who completed its own email-verification flow, so
    # directory-provisioned users are permanently false and cannot be fixed
    # from the Okta side. Set false ONLY for a single-tenant IdP whose
    # addresses are authoritative (corporate directory, HR-provisioned).
    #
    # This only controls whether an unverified login is accepted at all — for
    # a brand-new identity, or one already linked to an account. Accepted,
    # it leaves the account's address unconfirmed (`users.email_verified_at`),
    # so it still can't accept an invitation sent to that address or join a
    # workspace by its domain. It never lets
    # an unverified email link a *new* identity into a *different*,
    # pre-existing account: that always requires the IdP to assert
    # `email_verified=true`, regardless of this setting. See
    # UserStore.get_or_create_oidc_user.
    #
    # Exception: a legacy identity linked before issuers were tracked at all
    # resolves, and has its issuer backfilled, purely by matching its stored
    # subject — it never consults email, `email_verified`, or this setting.
    # That is not new here; it is the same subject-only match this login has
    # always done for such a row. See OidcIdentity's docstring in models.py.
    gateway_oidc_require_email_verified: bool = True
    # Which single sign-on the gateway offers. "oidc": the generic OIDC
    # client above, against any provider (off unless `GATEWAY_OIDC_*` are
    # set). "workos": WorkOS AuthKit's own sign-in, with the AuthKit
    # application in `WORKOS_CLIENT_ID` and its key in `WORKOS_API_KEY`, so the
    # gateway holds the person's AuthKit session and can end and follow it
    # (`gateway/workos_authkit.py`). The routes, the redirect URL setting, the
    # button label and the email-verified rule are the same for both.
    gateway_sign_in_provider: Literal["oidc", "workos"] = "oidc"
    # Lets the password login path be disabled (OIDC-only) without code changes.
    # Off by default under ORGANIZATION_DIRECTORY=workos, where WorkOS holds
    # every password; a value that is set wins either way.
    gateway_password_login_enabled: bool = True
    # Open self sign-up with email and password: anyone who can reach the
    # gateway can create an account. Only takes effect while password login is
    # enabled and gateway_signup_mode is "default_tenant", where the account
    # lands in tenant zero, or "open", where it lands in no workspace and the
    # web dashboard has it create one. Sign-up does not prove the address is
    # the person's, so the account starts unconfirmed and is mailed a link to
    # confirm it (`gateway/email_verification.py`); until it does, it can't
    # accept an invitation sent to that address or join a workspace by its
    # domain. Without a mail relay (GATEWAY_SMTP_HOST) no link can be sent.
    gateway_signup_enabled: bool = False
    # Counts every user created in the last hour (sign-up, admin-created and
    # OIDC first sign-in alike), read from the users table so it holds across
    # replicas. Sign-up is refused once the count reaches this.
    gateway_signup_max_per_hour: int = Field(default=20, ge=1)
    # Sign-ups from one client address in an hour, in front of the cap above,
    # so that one client cannot spend everyone's (`gateway/login_limits.py`).
    gateway_signup_max_per_hour_per_address: int = Field(default=5, ge=1)
    # Password sign-in guessing (`gateway/login_limits.py`). Failures with one
    # email address, whether or not an account has it, lock it out for
    # `gateway_login_lock_minutes` once there are this many within the window,
    # and the few before that make each next attempt wait a little longer. A
    # client address may fail more often, as many people can share one. A
    # success clears the email's count; the operator can clear it too
    # (`DELETE /users/{id}/sign-in-lock`). Kept in the `auth_attempts` table,
    # so the counts hold across replicas. Behind a proxy, client addresses are
    # counted only once uvicorn trusts the proxy (`FORWARDED_ALLOW_IPS`).
    #
    # The per-email lock is a trade-off, made on purpose: since failures from
    # anywhere count, anyone who knows a person's email can pause that
    # person's password sign-in for `gateway_login_lock_minutes` by failing
    # `gateway_login_max_failures` times with it, and keep it paused by
    # repeating that. It never touches their sessions or single sign-on.
    # Raising `gateway_login_max_failures` or shortening
    # `gateway_login_lock_minutes` makes such a lock cheaper to sit out and
    # costlier to keep up, at the price of more guesses at a password;
    # lowering them does the reverse. `switch.auth.sign_in_lockouts` counts
    # the lock-outs, so a run of them aimed at one person shows.
    gateway_login_max_failures: int = Field(default=10, ge=1)
    gateway_login_max_failures_per_address: int = Field(default=50, ge=1)
    gateway_login_failure_window_minutes: int = Field(default=15, ge=1)
    gateway_login_lock_minutes: int = Field(default=15, ge=1)
    # Password checks (one bcrypt comparison each, a few hundred milliseconds
    # of a CPU) one process runs at once, for sign-ins and password changes.
    # A slot is taken only after the attempt has passed the per-email and
    # per-address limits; one that finds them all taken waits up to the
    # seconds below for one, then is refused 429 and not counted
    # (`gateway/auth.py`). The wait must be above 0: a wait of 0 would refuse
    # every sign-in, a free slot included.
    gateway_password_checks_at_once: int = Field(default=4, ge=1)
    gateway_password_check_wait_seconds: float = Field(default=2.0, gt=0)
    # The name of a request header that a trusted edge in front of the server
    # (prod's WAF) adds to requests from countries where new accounts are not
    # offered. A request carrying it, with any value (empty included), may not
    # create an account: neither a first OIDC sign-in nor a password sign-up,
    # the two ways a person creates their own. The edge must therefore add it
    # only to requests it refuses, never set it to a "no" value for the rest.
    # Existing accounts sign in as before, and accounts that are not sign-ups
    # (`switch-accounts create`, the seeded admin, the bootstrap owner) are
    # unaffected.
    # Trusting the header's presence is safe, since a client that sends it
    # only refuses itself; its absence proves nothing, because the edge
    # decides where a request comes from and this server never checks. Unset
    # or blank turns the check off.
    gateway_signup_refused_header: str | None = None
    # How many cloud machines may exist at once across the whole server (one
    # count, not per workspace); 0 means this server
    # cannot run them. The `hosted_agents` flag is what offers them.
    hosted_launch_capacity: int = Field(default=0, ge=0)
    # How many live cloud machines may serve any one workspace, under
    # `hosted_launch_capacity`, so one workspace can't take every machine. A box
    # counts in the one workspace it serves. 0 means no per-workspace limit
    # (Core warns at start when machines can run), which an operator has to
    # choose: without it a few accounts could hold every machine.
    hosted_launch_capacity_per_workspace: int = Field(default=10, ge=0)
    # How many live cloud boxes one person may have, one per workspace they use
    # hosted agents in, so making more workspaces can't be used to get more
    # boxes. A claim for a new box past it is refused at once (waiting won't
    # free one). 0 means no per-person limit.
    hosted_boxes_per_person: int = Field(default=3, ge=0, le=100)
    # The warm pool: how many boxes wait, made ahead, for the
    # next person's first start. 0 makes none (and retires any waiting). Its
    # size is the deployment's to set, with no maximum here: the box ceiling
    # and the cost alarms are the spend stop. Waiting and requested pool boxes count towards
    # `hosted_launch_capacity` and `hosted_box_ceiling`, and Core refuses to
    # start if the pool would leave fewer than 2 of either for people.
    hosted_pool_size: int = Field(default=0, ge=0)
    hosted_idle_stop_minutes: int = Field(default=120, ge=0, le=1440)
    # How long a message may wait for room on a full box before it's let go and the agent shows
    # `waiting_too_long`. Sent to each box controller in Core's answer to its status report.
    # Separate from the box's 3-minute start timeout.
    hosted_wait_limit_minutes: int = Field(default=10, ge=1, le=60)
    hosted_disk_retention_days: int = Field(default=7, ge=1, le=90)
    # A box with no managed agents yet, claimed or brought back less than this
    # long ago, is onboarding: Core never retains or removes it, and an idle one
    # sleeps instead, so a person who takes their time setting up isn't stuck.
    # Past it, an agentless box is retained as before (the cost cap). 0 is off.
    hosted_onboarding_grace_hours: int = Field(default=24, ge=0, le=168)
    # How fast and how many boxes Core asks the box provisioner for: a burst
    # or a slow trickle can't fill the cluster.
    hosted_provisions_per_minute: int = Field(default=5, ge=1, le=60)
    hosted_box_ceiling: int = Field(default=50, ge=1, le=10_000)
    # The box image update now rolling out (`HostedBoxUpdate`), or none: its
    # urgency, for the operator's target image. Without one, the operator's
    # reported target is rolled out as `low`.
    hosted_box_update: HostedBoxUpdate | None = None
    # The most boxes one hosted sweep (every 15 seconds) puts to sleep for an
    # update at a quiet spell, and at a deadline (a budget of its own, so
    # quiet stops never starve deadline ones): a gate opening or a critical
    # update doesn't stop, and then wake, every box at once.
    hosted_box_update_stops_per_sweep: int = Field(default=20, ge=1, le=10_000)
    hosted_box_update_deadline_stops_per_sweep: int = Field(default=50, ge=1, le=10_000)
    # Boxes behind on a critical update put to sleep per sweep, any reason:
    # unset (the default) means no limit, as a critical update puts speed
    # first, at the cost of every node pulling the new image at once.
    hosted_box_update_critical_stops_per_sweep: int | None = Field(
        default=None, ge=1, le=100_000
    )
    # How long a record of each service token Core issued is kept: which agent,
    # on whose connection, through which controller, with what reach. Records
    # of agent secrets delivered into sessions are kept as long.
    service_token_retention_days: int = Field(default=30, ge=1)
    hosted_controller_config_path: str | None = None
    # Visibility. The keyed-id key: a file only Core's user can
    # read (0400), never an environment variable. Its version prefixes every
    # keyed id, so ids from an old key show up as not matching.
    visibility_keyed_id_key_path: str | None = None
    visibility_keyed_id_key_version: str = Field(default="k1", pattern=r"^k[0-9]{1,3}$")
    # The Switch operator list: `{"operators": [user ids]}`, owner-only like
    # the key, re-read when it changes. Unset, nobody is an operator. Separate
    # from `users.role == "admin"` on purpose: that bit carries
    # full workspace access, content included.
    visibility_operators_path: str | None = None
    # Operator rate limits: actions are
    # pause, resume, restart and drain together, one drain counting as one.
    # Raising one is allowed but warned about at start (`operator_limits`).
    visibility_operator_actions_per_hour: int = Field(default=10, ge=1, le=1000)
    visibility_operator_actions_server_per_hour: int = Field(
        default=30, ge=1, le=10_000
    )
    visibility_operator_reveals_per_hour: int = Field(default=30, ge=1, le=1000)
    # A11: this many actions by one operator within the window raise the alert.
    visibility_operator_bulk_actions: int = Field(default=3, ge=1, le=1000)
    visibility_operator_bulk_window_minutes: int = Field(default=10, ge=1, le=1440)
    # At most this many drains in 24 hours across every operator
    # Raising it is allowed, to 20, but warned about.
    visibility_operator_drains_per_day: int = Field(default=3, ge=1, le=20)
    hosted_github_config_path: str | None = None
    # The GitHub App this deployment connects people's GitHub accounts through
    # and issues repository tokens from: its JSON settings
    # ({client_id, client_secret, slug, origin}) and the absolute path to its
    # signing key. Both or neither. Unset, GitHub is shown as not set up here,
    # unless the deprecated hosted settings above still name an App.
    github_app_config_path: str | None = None
    github_app_private_key_path: str | None = None
    # Catalog services switched off on this server, each with the reason
    # people are shown, as JSON: {"<slug>": "<reason>"}. An empty reason shows
    # "Switched off on this server." A switched-off service is listed with its
    # reason, and cannot be connected, granted or issued; disconnecting still
    # works. Unknown slugs stop the server.
    disabled_services: dict[str, str] = Field(default_factory=dict)
    # Catalog services that reach what one of their entry's access profiles
    # does on this server, in place of the entry's own levels, as JSON:
    # {"<slug>": "<profile>"}. For a vendor that reviews an app before it may
    # ask for some scopes, e.g. {"google-workspace": "drive-file"}. Unknown
    # services or profiles stop the server.
    service_access_profiles: dict[str, str] = Field(default_factory=dict)
    # Catalog services whose app this server registered at the vendor is
    # still waiting on the vendor's review, as JSON: ["<slug>", ...]. Until the
    # vendor passes it, its consent page warns that the app is unverified, so
    # a person about to sign in through the server's app is told what they
    # will see and how to go on. An organization's own app is never marked.
    # Take a service out once the vendor passes the app. A malformed name
    # stops the server; a service that does not sign in through an app the
    # server registers is ignored with a warning.
    service_apps_in_review: list[str] = Field(default_factory=list)
    # Where a service's sign-ins come back, for a catalog entry that lists more
    # than one way (Atlassian's, Datadog's), as JSON:
    # {"<slug>": "loopback" | "core"}.
    # `loopback` is Switch Console's listener on the person's computer; `core`
    # is this server's own callback,
    # `<GATEWAY_PUBLIC_URL>/gateway/service-connections/<slug>/flows/callback`,
    # which a vendor may refuse until its admin allow-lists it (Atlassian: each
    # site's admin; Datadog: each organization's admin). A service not named comes back the first way its entry
    # lists. A slug not in the catalog, or a way its entry does not list, stops
    # the server; `core` without GATEWAY_PUBLIC_URL is a warning at startup,
    # and that service signs in through loopback where its entry lists it.
    # This names the way back for Switch Console's sign-ins only: one started
    # in the gateway always comes back to Core's callback, which is registered
    # wherever the entry lists `core` and GATEWAY_PUBLIC_URL is set. Set the
    # same value on every replica: they share one registered client per
    # service.
    service_sign_in_redirect: dict[str, _RedirectMode] = Field(default_factory=dict)
    # Where the dashboard offers to sign in to a connector whose vendor
    # admits this server's callback only once its admin approves it (Atlassian,
    # Datadog) with a manual step: the vendor sends the browser to a loopback
    # address, which the person pastes back. `auto` offers it except on a
    # server whose GATEWAY_PUBLIC_URL is a loopback address (local
    # development), whose own callback a vendor takes without approval. A
    # server with no GATEWAY_PUBLIC_URL offers it, as its only web sign-in.
    # `always` offers it everywhere, to try it.
    service_manual_sign_in: Literal["auto", "always"] = "auto"
    # Whether a connector that takes a credential pasted in place of its
    # sign-in offers one that never expires (its catalog method says
    # `expires: never`, such as API and application keys), and hands it to
    # agents. Off, such a method is not offered, cannot be connected, and a
    # connection made with one while it was on must be reconnected another
    # way; a pasted credential its vendor ends (`expires: vendor`, a token
    # made with an end date) is offered either way. A never-expiring key can
    # only be revoked at the vendor: disconnecting or removing a grant
    # forgets it in Switch but leaves it working. The same goes for an
    # `api_key` catalog entry whose key its entry lets agents be handed (its
    # token names a max_lifetime, as Marketo's does): off, it cannot be
    # connected or granted. `true` allows them for every connector; a
    # comma-separated list of connectors (`marketo`) only for those.
    allow_non_expiring_keys: Annotated[bool | frozenset[str], NoDecode] = False

    @field_validator("allow_non_expiring_keys", mode="before")
    @classmethod
    def _parse_allow_non_expiring_keys(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off", ""):
            return False
        slugs = frozenset(part.strip() for part in text.split(",") if part.strip())
        for slug in sorted(slugs):
            if not _SERVICE_SLUG_RE.fullmatch(slug):
                raise ValueError(
                    "ALLOW_NON_EXPIRING_KEYS is true, false, or a comma-separated "
                    f"list of connectors, not {slug!r}"
                )
        return slugs

    # Sets the Secure flag on the gateway's cookies (the switch_auth session
    # and the OIDC sign-in cookie), so they are never sent over plain HTTP.
    # Only a local stack served over http:// should turn it off.
    gateway_cookie_secure: bool = True

    # Off by default: a person who belongs to more than one tenant and has not
    # selected one on their session gets the same 403 a single-tenant
    # deployment already returns today, rather than a 409 listing the tenants
    # to choose from. The 409 is a breaking change for a client that has never
    # had to handle it — set true only once the client that will authenticate
    # against this deployment knows what to do with it. See
    # docs/old/multi-tenancy-phase2-tenants.md, §4.
    gateway_tenant_choice_enabled: bool = False

    # What a person signing in through the IdP for the first time gets.
    #
    # "default_tenant": joined to the deployment's one pre-existing workspace,
    #   tenant zero. Right for a single-organisation deployment, and what every
    #   deployment did before sign-up existed.
    # "invite_only": an account and no workspace. They get in by accepting an
    #   invitation; only an operator may create a workspace.
    # "open": an account and no workspace, and they may create their own, up to
    #   gateway_max_workspaces_per_user.
    #
    # Who may sign in at all is the IdP's decision, not this one: this only
    # decides where a new account lands. Accounts the operator creates
    # (`switch-accounts create`) join no workspace.
    gateway_signup_mode: Literal["default_tenant", "invite_only", "open"] = (
        "default_tenant"
    )

    # How many workspaces one person may create here. 0 turns creating one
    # into a 403 outright, so this single value is both the cap and the gate.
    #
    # It exists because workspace creation is an amplification vector rather
    # than just a row: `all_tenant_ids()` drives a fan-out per tenant at boot
    # and a sweep every few seconds, across clients, collaboration bridges and
    # rooms. Unbounded self-service creation therefore buys steady-state work
    # in the deployment, not storage.
    #
    # Counts workspaces created (`users.workspaces_created`), so being invited
    # into someone else's workspace never spends an allowance the invitee
    # cannot get back. Deployment
    # operators (`users.role == "admin"`) are exempt, on the same grounds as
    # every other operator bypass in `authz.py`: this bounds self-service, and
    # an operator provisioning workspaces for other people is not that.
    # docs/old/multi-tenancy-phase2-tenants.md, §5.
    gateway_max_workspaces_per_user: int = 3

    # How much one person and one workspace may create (`quotas.py`), counted
    # in the database so every process agrees. A person is counted in the
    # workspace they create in. Operators are exempt, as from the workspace
    # quota. A request past one is refused, naming the setting; nothing that
    # exists is deleted. The defaults sit well above ordinary use: an official
    # template creates at most 3 agents and 1 room, and a group request at
    # most 50 rooms, so the hourly room rate admits two of those. A subagent
    # is counted against its parent, not its owner or the workspace: one
    # coding agent can bring a few dozen.
    quota_agents_per_user: int = Field(default=100, ge=1)
    quota_agents_per_workspace: int = Field(default=500, ge=1)
    quota_subagents_per_agent: int = Field(default=100, ge=1)
    quota_rooms_per_workspace: int = Field(default=5000, ge=1)
    quota_rooms_per_user_per_hour: int = Field(default=100, ge=1)
    quota_api_keys_per_user: int = Field(default=50, ge=1)
    quota_controllers_per_user: int = Field(default=20, ge=1)
    quota_enrollment_codes_per_user: int = Field(default=10, ge=1)

    # Each person may create one organization (`users.organizations_created`),
    # and each organization has one workspace: anyone else joins by
    # invitation. Bounds self-service only, so the platform operator may
    # still create either, and organizations and workspaces that already
    # exist are left as they are. Off restores the older model, where an
    # organization's `org_admin` adds workspaces to it and a person creates
    # organizations up to gateway_max_workspaces_per_user. Unset follows the
    # deployment: on for Switch Cloud, off otherwise. Read it through
    # `one_organization_one_workspace`.
    gateway_one_organization_one_workspace: bool | None = None

    # Self-service account deletion (`DELETE /auth/me` and `GET /auth/me/deletion`
    # with `mode=delete`). Off by default while Switch Rooms and Switch Trust
    # share one WorkOS environment: deleting an account with its organizations
    # can remove the shared WorkOS organization and user without notifying
    # Switch Trust. Re-enable once cross-product deletion is coordinated.
    gateway_allow_account_deletion: bool = False

    # Test and canary servers only. Lets a person wipe their own account
    # through `POST /auth/me/reset-test-account`: the messaging apps, rooms,
    # agents, machines, workspaces and organization they alone are in, and
    # the account itself. Irreversible. Off everywhere else.
    gateway_allow_test_account_reset: bool = False

    # Who keeps the record of organizations and their members
    # (`organization_directory.py`). "local": this server, in its own tables.
    # "workos": the WorkOS environment behind the gateway's OIDC sign-in, read
    # with `WORKOS_API_KEY`; organization membership comes from there, and
    # workspaces and their roles stay here.
    organization_directory: Literal["local", "workos"] = "local"
    workos_api_key: str | None = None
    workos_api_url: str = "https://api.workos.com"
    # Changes made from Switch to a linked organization's members, sent to
    # the service every product in the WorkOS environment changes them
    # through (`members_service.py`), with the admin's own WorkOS access
    # token, renewed from their sign-in (`gateway/admin_tokens.py`). Unset,
    # Switch takes nothing to WorkOS, refuses what grants, and what it takes
    # away lasts only until WorkOS is read again. `WORKOS_CLIENT_ID` is the
    # AuthKit application people sign in through.
    members_service_url: str | None = None
    workos_client_id: str | None = None

    # Outbound mail for invitations addressed to an e-mail. Setting the host
    # turns it on; any SMTP relay works. Unset, an addressed invitation is
    # still created and the admin is told nothing was sent, so they can share
    # the link themselves. The link is built from `frontend_base_url` — never
    # from the request's Host header, which the requester controls.
    gateway_smtp_host: str | None = None
    gateway_smtp_port: int = 587
    # "starttls" upgrades a plain connection (port 587), "tls" connects over
    # TLS from the start (port 465), "none" is for a local relay only.
    gateway_smtp_tls: Literal["starttls", "tls", "none"] = "starttls"
    gateway_smtp_username: str | None = None
    gateway_smtp_password: str | None = None
    gateway_smtp_from: str | None = None
    # How many e-mailed invitations one workspace may send in 24 hours. With
    # sign-up open anyone can create a workspace, so without this the server is
    # a relay for mail to arbitrary addresses. Operators are not limited.
    gateway_invite_emails_per_day: int = 50
    # How many email-confirmation links the whole server may mail in 24
    # hours, across every account (`gateway/email_verification.py`). Each
    # account is limited on its own as well; this bounds what many accounts
    # signed up with other people's addresses could send through the relay.
    gateway_email_confirmations_per_day: int = Field(default=500, ge=1)
    # Where the dashboard's "Contact support" dialog sends what people write
    # (`gateway/support.py`), on Switch Cloud only, through the relay above.
    # Each person may send `gateway_support_requests_per_hour` an hour, and
    # each workspace `gateway_support_requests_per_day` a day, so the
    # dialog cannot be used to flood the inbox.
    gateway_support_email: str = "support@switchagents.ai"
    gateway_support_requests_per_hour: int = Field(default=5, ge=1)
    gateway_support_requests_per_day: int = Field(default=50, ge=1)

    # ── Logging ──────────────────────────────────────────────────────────────
    # "text" for a terminal, "json" for a log pipeline that parses fields.
    log_format: str = "text"
    log_level: str = "INFO"
    switch_log_level: str = "INFO"
    # Emitted on every JSON log line as `service` / `env`, matching what a log
    # pipeline expects to group and filter by. `environment` is the deployment
    # (pilot, development, demo, public), not the machine.
    service_name: str = "switch-core"
    environment: str | None = None
    # The Kubernetes pod this process runs in, from the downward API. It names
    # the process everywhere one process has to be told from another: its
    # lease row, the controller connections it holds, the signals it sends,
    # its log lines and its metrics (`process_identity.py`). Unset outside
    # Kubernetes, where the host name stands in.
    pod_name: str | None = None
    # How many switch-core processes the deployment runs against this
    # database. Read for the connection budget checked at boot
    # (`db/connection_budget.py`) and for whether a dead LISTEN connection
    # takes this process out of service: with one replica there is no other
    # to send traffic to, so it does not.
    core_replicas: int = Field(default=1, ge=1)

    # The most messages one room, and one workspace, take whoever sends them
    # (`delivery/send_ceilings.py`): `burst` at once, then `per_minute`, kept
    # by each process as its `core_replicas`-th share. A sender's requests
    # land on whichever process the load balancer picks, and a bridged room's
    # people all reach the process holding its bridge, so what one sender can
    # count on is one process's share. The defaults leave that share above
    # one sender's own allowance (`message_rate_burst`,
    # `message_rate_per_second`: 30 at once, then 2 a second) with up to 4
    # replicas: 60 at once, then 4 a second, in a room. So a room's ceiling is
    # reached by several senders at full rate together, not by one.
    room_message_burst: int = Field(default=240, ge=1)
    room_messages_per_minute: float = Field(default=960.0, gt=0)
    workspace_message_burst: int = Field(default=2400, ge=1)
    workspace_messages_per_minute: float = Field(default=9600.0, gt=0)

    # The placeholder a log line carries when no tenant is bound at all —
    # deliberately not a tenant id, and it must not be set to one. An
    # authenticated request binds the caller's tenant (`gateway/auth.py`,
    # `bridges/agent/auth.py`); background work binds the tenant of the row it
    # is acting on (`tenant_context.py`); `LogContextFilter` prefers either
    # over this. What is left is code that has bound neither, which cannot
    # write a scoped row at all — `db/models.require_tenant_id` raises — so
    # this value never names where anything landed. Set it to a real tenant's
    # id and it starts to: every unattributed line in the deployment would be
    # indistinguishable from that tenant's own when an operator filters on
    # `tenant_id`.
    tenant_id: str = "default"

    # ── Observability ────────────────────────────────────────────────────────
    # The OTLP/HTTP collector, as a base URL with no path: signals are appended
    # as `/v1/metrics` and `/v1/logs`, the `OTEL_EXPORTER_OTLP_ENDPOINT`
    # convention. Unset — the default — means nothing leaves the process.
    otlp_endpoint: str | None = None

    # Logs are off because they already reach the container's output; a second
    # copy over the network is a volume decision for whoever pays for it.
    # No traces setting: nothing produces spans, and a flag that changes
    # nothing is a configuration surface that lies about what it controls.
    otlp_metrics_enabled: bool = True
    otlp_logs_enabled: bool = False

    # `key=value` pairs, comma-separated, on every OTLP request. Usually an API
    # key for a collector that authenticates.
    otlp_headers: str | None = None

    otlp_timeout_seconds: float = 10.0
    otlp_export_interval_seconds: float = 60.0

    # Which deployment a measurement came from. Required whenever reporting is
    # on, because the collector drops payloads without one in silence and with
    # a 200 — a deployment that omitted it would look configured and appear in
    # no dashboard. Not generated per process: a fresh id each restart makes
    # one deployment look like an endless population of installs.
    #
    # Both streams use this value, so a deployment reporting metrics and usage
    # is one subject downstream. Product telemetry falls back to an id in the
    # database, which also carries the install date no env var can supply.
    deployment_id: str | None = None

    # ── Product telemetry ────────────────────────────────────────────────────
    # Usage reporting, separate from the operational export above and
    # deliberately so. That one names *a collector* — often the customer's own
    # — and carries how the server is behaving. This one carries how the
    # product is being used, and goes to the analytics relay. A self-hosted
    # deployment pointing its metrics at its own Datadog must not thereby send
    # its usage analytics there too, and Flint must not receive a customer's
    # operational metrics. Same wire format, same client, two destinations.
    #
    # **Off unless switched on, and that default is deliberate.** A Switch
    # server may be a customer's, and the usage may be theirs, so reporting it
    # is a decision an operator makes rather than one they discover. When this
    # is false nothing is collected and no request is made.
    #
    # What is reported is fixed in `telemetry/catalogue.py` and explained in
    # `docs/old/telemetry-events.md`: counts, durations and values from closed
    # sets, never an identifier for a room, tenant, agent, user or message, and
    # never free text. The catalogue is enforced at the boundary rather than
    # trusted.
    telemetry_enabled: bool = False

    # Base URL of the relay, no path — `/v1/logs` is appended, the same
    # convention `otlp_endpoint` above follows. Defaults to the company relay,
    # which is where Switch Console already reports, so one pipeline carries
    # both. Override to point a development run at a local sink.
    telemetry_endpoint: str = "https://telemetry.switchagents.ai"

    # How long to wait on the relay before giving up on a single event.
    # Telemetry is never worth delaying real work for, and a send that is
    # already this late is not worth finishing.
    telemetry_timeout_seconds: float = 10.0

    # How often the daily telemetry pass runs (the rooms that became active,
    # `telemetry/reporter.py`). Hours rather than a fixed clock time so a
    # deployment does not have to care which timezone it is in; the schedule
    # is anchored to the last pass, not to how long this process has been up.
    # The name is kept from when the pass sent a usage snapshot.
    telemetry_snapshot_interval_hours: float = 24.0

    # Which Amplitude project this deployment's usage lands in, sent as
    # `switch_trust.env`. The relay keeps one project per environment and files an
    # event naming none, or `prod`, under production — which is what every
    # customer's deployment is, and why it is the default for a release. A
    # build that is not a release (a `.dev` version) reports as `dev` unless
    # this is set (`telemetry.setup.telemetry_environment`). Our own
    # non-customer servers say so here: `dev` for the development deployment,
    # `local` for a developer's machine (`just init-env` writes it), so their
    # usage never reads as adoption. Any other value is refused at startup,
    # because the relay drops an event naming an environment it has no project
    # for.
    telemetry_environment: Literal["prod", "staging", "dev", "local"] = "prod"

    # Whether this deployment is one of the company's own, sent as
    # `switch_trust.internal` so staff usage can be told from adoption. A customer's
    # deployment never sets it. Within a deployment, staff accounts are counted
    # separately by email domain whether or not this is set.
    telemetry_internal: bool = False

    # Workspaces whose events are never sent, by name: a JSON list of
    # shell-style patterns, matched whatever the case
    # (`["prod-loadtest-*"]`). For a load test on a live deployment, whose
    # thousands of agents and messages are nobody's usage and whose message
    # events carry nothing to take them out by afterwards. The daily counts
    # leave these workspaces out too. Anyone who can rename a workspace can
    # name it to match, so pick a pattern customers would not
    # (`telemetry/excluded.py`). Empty leaves nothing out.
    telemetry_excluded_workspaces: list[str] = []

    # Whether agents and people may be drawn by outside avatar services. An
    # agent with no icon of its own wears a face from api.dicebear.com seeded
    # with its name, and a person relayed from another platform a lettered
    # badge from ui-avatars.com with their name in the URL, so the services
    # see the name. Slack and Discord fetch the image on their own servers and
    # serve their copy, Teams draws it inside each card (some Teams clients may
    # load it from the service directly), the Mattermost adapter fetches it
    # from this server, and Switch Console loads it on each user's machine.
    # False sends no such URL anywhere, stored ones included: each platform
    # shows its own default icon (a Mattermost bot keeps the image it already
    # has), new agents get no generated icon, setting an icon on one of those
    # services is refused, and Switch Console stops drawing them for this
    # server's agents.
    third_party_avatars_enabled: bool = True

    server_host: str = "0.0.0.0"
    server_port: int = 8000
    # The addresses whose `X-Forwarded-For` / `X-Forwarded-Proto` uvicorn
    # believes: comma-separated IPs or CIDRs of the ingress or load balancer
    # in front of this server. A request from anywhere else keeps its own
    # connection address, which is what the access log, sign-in events and
    # the refusal breaker report. The same variable uvicorn itself reads.
    # `*` believes every caller, so anyone can claim any address.
    forwarded_allow_ips: str = "127.0.0.1"

    # Where collaboration bridges take platform callbacks. Only a Mattermost
    # button press needs one today: the press is delivered by the Mattermost
    # server to a URL, where every other platform Switch bridges to sends it
    # down a connection Switch already holds open.
    #
    # A socket of its own, not a route on the port above, which carries the
    # agent API, the MCP server and the operator dashboard. What an operator
    # has to expose for a button to work should be callbacks and nothing else,
    # so that one over-broad proxy rule cannot publish the other three. It
    # stays unbound in a deployment where no bridge asks to be called back.
    collaboration_callback_host: str = "0.0.0.0"
    collaboration_callback_port: int = 8081

    frontend_base_url: str | None = None

    # Switch Trust's web app, which the dashboard's product switcher opens:
    # the public one unless this deployment pairs with another (a staging
    # Trust, say).
    trust_app_url: str = PUBLIC_TRUST_APP_URL

    # Switch Trust's API endpoint, where organizations' guardrails policies
    # are checked and their agent inventories sent: the public one unless
    # this deployment pairs with another (dev or staging Trust, say).
    trust_api_url: str = PUBLIC_TRUST_API_URL

    @field_validator("trust_app_url", mode="before")
    @classmethod
    def _check_trust_app_url(cls, value: object) -> object:
        # `TRUST_APP_URL=` is how an env file leaves it to the default.
        if value is None or (isinstance(value, str) and not value.strip()):
            return PUBLIC_TRUST_APP_URL
        if not isinstance(value, str):
            return value
        parts = urlsplit(value.strip())
        if parts.scheme != "https" or not parts.netloc:
            raise ValueError(
                f"TRUST_APP_URL must be an https:// address, not {value!r}"
            )
        return value.strip().rstrip("/")

    @field_validator("trust_api_url", mode="before")
    @classmethod
    def _check_trust_api_url(cls, value: object) -> object:
        # `TRUST_API_URL=` is how an env file leaves it to the default.
        if value is None or (isinstance(value, str) and not value.strip()):
            return PUBLIC_TRUST_API_URL
        if not isinstance(value, str):
            return value
        parts = urlsplit(value.strip())
        if parts.scheme != "https" or not parts.netloc:
            raise ValueError(
                f"TRUST_API_URL must be an https:// address, not {value!r}"
            )
        return value.strip().rstrip("/")

    # Public origin (scheme + host, no path) of the Switch API — the same host
    # Switch Console reports as its `server`, e.g. https://switch-api.<tailnet>.ts.net.
    # Distinct from `frontend_base_url`, which is the operator UI. Powers the
    # `switchdash://` deeplink HTTP redirect (`/deeplink/session`, served on the
    # agent-bridge app) so the "Open in Switch Console" link is clickable on platforms
    # that only linkify http(s) (Discord, and any future http-only bridge). When
    # unset, the raw `switchdash://` deeplink is posted as-is. Also the
    # `--server` an agent controller enrolls against, which the gateway's Add
    # machine dialog shows; unset, it shows no enrollment command.
    #
    # Connectors send people back here after they sign in at the vendor. A
    # GitHub App saved under Connector apps is called back at
    # `<this>/gateway/provider-connections/github/callback`, and GitHub calls
    # back only to https, or to loopback http (localhost, 127.0.0.1 or ::1), as
    # a server Switch Console runs has; any other http address leaves GitHub
    # unavailable here. A connector that signs in through Core's own callback
    # (Google Workspace, Airtable) is called back at
    # `<this>/gateway/service-connections/<service>/flows/callback`. Unset,
    # neither can be set up under Connector apps.
    gateway_public_url: str | None = None

    # Extra origins Switch web's cookie requests may come from, beyond
    # GATEWAY_PUBLIC_URL, FRONTEND_BASE_URL and the sign-in host: for local
    # development only (the Vite dev server, `["http://localhost:5173"]`), a
    # JSON list. Each is scheme://host[:port]; plain http:// only for a
    # loopback host. Any entry is warned about at start (`origin_check`).
    gateway_extra_origins: list[str] = []

    @field_validator("gateway_extra_origins")
    @classmethod
    def _check_extra_origins(cls, value: list[str]) -> list[str]:
        if len(value) > 20:
            raise ValueError("GATEWAY_EXTRA_ORIGINS holds at most 20 origins")
        return [check_extra_origin(entry) for entry in value]

    # The largest body an agent may send a app's store through Switch's
    # relay (`apps/relay.py`), and the largest answer it passes back: a
    # design's upload, say. Checked before anything reads the body.
    app_relay_max_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)

    # Optional object store for the files of items of kind `files` that
    # Switch keeps for apps (`apps/object_storage.py`). With a bucket
    # set, such a file is an object there: Switch signs a link to put it and
    # one to get it, and its bytes never pass through Switch. Unset, they are
    # kept in the database and a file is at most APP_RELAY_MAX_BYTES.
    # Browsers send files to the bucket from the apps address (APPS_URL),
    # so the bucket's CORS rules must allow PUT from that origin.
    app_s3_bucket: str | None = None
    app_s3_prefix: str = ""
    app_s3_region: str | None = None
    app_s3_endpoint_url: str | None = None
    app_s3_allow_insecure_endpoint: bool = False
    app_s3_addressing_style: Literal["auto", "path", "virtual"] = "auto"
    app_s3_kms_key_id: str | None = None
    # The largest file sent to the bucket: capped at 500 MiB by default (at
    # most what S3 takes in one PUT).
    app_file_max_bytes: int = Field(
        default=500 * 1024 * 1024, ge=1, le=SINGLE_PUT_MAX_BYTES
    )
    # Largest hosted app package zip (zipped or unpacked).
    app_package_max_bytes: int = Field(
        default=25 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024
    )
    # How many files one item of kind `files` holds.
    app_item_max_files: int = Field(default=5000, ge=1)
    # Per-workspace & per-room Apps resource quotas.
    apps_max_per_workspace: int = Field(default=25, ge=1)
    apps_max_versions_per_app: int = Field(default=20, ge=1)
    apps_max_workspace_blob_bytes: int = Field(default=250 * 1024 * 1024, ge=1024)
    apps_max_items_per_room: int = Field(default=50, ge=1)
    # Admission / rate-limit ceilings on `/apps/*` per switch-core replica.
    apps_requests_at_once: int = Field(default=12, ge=1)
    apps_uploads_at_once: int = Field(default=3, ge=1)
    apps_rate_limit_per_second: float = Field(default=30.0, gt=0)
    apps_rate_limit_burst: int = Field(default=60, ge=1)
    # Default server rollout mode for Apps when no server_settings override is
    # set: 'allowlist' (opt-in per org/workspace, safe for prod Beta) or
    # 'enabled_by_default' (every workspace unless explicitly disabled).
    apps_rollout_mode: Literal["allowlist", "enabled_by_default"] = "enabled_by_default"
    # Optional directory of built official app packages (`<slug>/app.json` + `ui/`)
    # loaded into the global official catalog by `switch-official-apps sync`.
    official_apps_dir: str | None = None

    @property
    def app_object_store_settings(self) -> ObjectStoreSettings:
        return ObjectStoreSettings(
            bucket=(self.app_s3_bucket or "").strip() or None,
            prefix=(self.app_s3_prefix or "").strip().rstrip("/"),
            region=(self.app_s3_region or "").strip() or None,
            endpoint_url=(self.app_s3_endpoint_url or "").strip() or None,
            allow_insecure_endpoint=self.app_s3_allow_insecure_endpoint,
            addressing_style=self.app_s3_addressing_style,
            kms_key_id=(self.app_s3_kms_key_id or "").strip() or None,
        )

    @model_validator(mode="after")
    def _validate_app_object_store(self) -> "SwitchConfig":
        self.app_object_store_settings.validate()
        return self

    # The public address, on a host that is not the dashboard's, at which
    # Switch serves to browsers the screens of apps it hosts
    # (`apps/hosted.py`) and the items of apps whose store it keeps
    # (`apps/kept_store.py`): scheme, host and optional port only, https
    # except on a loopback host, e.g. https://apps.example.com. A host of its
    # own, because what is served there is code a workspace uploaded, and a
    # page's reach in a browser is its host. Unset, installing a app with
    # hosted screens or a kept store is refused. Ignored with the `apps`
    # feature flag off.
    apps_url: str | None = None

    @field_validator("apps_url", mode="before")
    @classmethod
    def _check_apps_url(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError("APPS_URL is an address")
        return check_apps_url(value)

    # Hosts callers reach Switch at over TLS that is ended in front of it by
    # something that sends no forwarded headers Switch trusts (a load
    # balancer passing plain TCP, a private link, a tailnet proxy): a request
    # on one looks like plain http here. An address Switch builds for a caller
    # from the address it reached Switch at (`apps/relay.py`) uses https on
    # these hosts. GATEWAY_PUBLIC_URL's host counts when that address is
    # https. Host names only, e.g. ["switch.private.example.com"].
    tls_terminated_hosts: list[str] = []

    @field_validator("tls_terminated_hosts")
    @classmethod
    def _tls_hosts_are_host_names(cls, value: list[str]) -> list[str]:
        for host in value:
            if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                raise ValueError(
                    "TLS_TERMINATED_HOSTS lists host names only, such as "
                    f"switch.example.com; got {host!r}"
                )
        return [host.lower() for host in value]

    @property
    def https_hosts(self) -> frozenset[str]:
        """The hosts a caller reaches Switch at over https, whatever the
        request looks like here: TLS_TERMINATED_HOSTS, and GATEWAY_PUBLIC_URL's
        host when that address is https."""
        hosts = set(self.tls_terminated_hosts)
        if self.gateway_public_url:
            public = urlsplit(self.gateway_public_url)
            if public.scheme == "https" and public.hostname:
                hosts.add(public.hostname.lower())
        return frozenset(hosts)

    # The operator dashboard's build output (the `dist/` that `npm run build`
    # writes in gateway/). Set, and switch-core serves the dashboard on its own
    # port beside the API, so the server has one address; the image sets it.
    # Unset or empty, it serves no dashboard: a development run uses the Vite
    # dev server instead. Set to a directory with no build in it is a startup
    # error. With it set, links to the dashboard default to GATEWAY_PUBLIC_URL
    # when FRONTEND_BASE_URL is unset (`dashboard_base_url`).
    gateway_ui_dir: Path | None = None

    @field_validator("gateway_ui_dir", mode="before")
    @classmethod
    def _blank_gateway_ui_dir_is_unset(cls, value: object) -> object:
        # `GATEWAY_UI_DIR=` is how an env file or a chart turns it off, and
        # `Path("")` would otherwise be the working directory.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # Credentials of the distributed Slack app *we* registered — the one a
    # customer installs by clicking a button, as opposed to the app an operator
    # registers themselves and pastes tokens for. See
    # `docs/old/bridges/SLACK_DISTRIBUTED_APP.md`.
    #
    # Setting all three is what enables workspace installs at all: there is no
    # separate on/off switch, because an app with no credentials is not an app.
    # Setting some is a mistake and is refused at startup.
    #
    # The signing secret is the one that must never be treated as optional in
    # spirit: it is the whole of what distinguishes a Slack event from a post by
    # anyone who learned the URL.
    slack_app_client_id: str | None = None
    slack_app_client_secret: str | None = None
    slack_app_signing_secret: str | None = None

    # The distributed Discord app (`DISCORD_DISTRIBUTED_APP.md`): the one app
    # *we* register and a customer adds to their server, distinct from the
    # self-registered app whose token an operator pastes in.
    #
    # Four values and not three, and the shape difference from Slack is the last
    # one: Discord grants no per-install token, so the bot token is deployment
    # config that lives *here* and is injected into the one shared Gateway
    # connection — not captured per install the way a Slack workspace token is.
    # As with Slack, setting all of them is what enables installs (registration
    # is the feature flag) and setting some is a startup error.
    discord_app_client_id: str | None = None
    discord_app_client_secret: str | None = None
    discord_app_bot_token: str | None = None
    discord_app_application_id: str | None = None

    # Whether the shared Gateway connection requests the privileged message-
    # content intent. Off by default (mention-only): the connection opens
    # unapproved and agents still see mentions of the bot and its own messages.
    # Requesting it while unapproved closes the connection past Discord's
    # ~100-guild verification threshold, so it is a deliberate flag flipped once
    # the app is verified — not something inferred (decision #5).
    discord_app_message_content: bool = False

    # Whether the shared Gateway connection requests the privileged server-
    # members intent. Off by default, and privileged the same way message
    # content is: requesting it unapproved closes the connection past the
    # ~100-guild threshold. Off, member lookups fall back to API fetches; on
    # (once verified), the bot fills its member cache. Its own flag rather than
    # riding message content's, because the two are approved independently.
    discord_app_members: bool = False

    # The distributed Microsoft Teams app (`TEAMS_DISTRIBUTED_APP.md`): one
    # multi-tenant Entra app registration, backing a SingleTenant Azure Bot in
    # *our* directory, that a customer's Microsoft admin approves for their
    # organisation. Distinct from the bring-your-own Teams app, whose
    # credentials an operator pastes into a bridge.
    #
    # Like Discord, Microsoft grants no per-install credential: the app's one
    # credential reaches every organisation that approved it, so it lives here
    # and never in a bridge row. Setting the app id enables installs; setting
    # some of what it needs and not the rest is a startup error.
    teams_app_client_id: str | None = None
    # Our own directory, where the bot is registered. Bot Connector tokens for
    # a SingleTenant bot can only come from here, so it is a directory id —
    # never `common` or `organizations`.
    teams_app_tenant_id: str | None = None

    # How the app proves who it is to Microsoft: exactly one of a client
    # secret, a certificate with its private key, or a workload-identity token
    # file (a federated credential, so no secret exists at all). A secret is
    # the simplest and expires; the other two are what a deployment should run.
    teams_app_client_secret: str | None = None
    teams_app_certificate: str | None = None
    teams_app_certificate_private_key: str | None = None
    teams_app_federated_token_file: str | None = None

    # The keypair Graph encrypts captured channel messages to. One per
    # deployment rather than per bridge: a notification has to be decrypted
    # before anything says which organisation it belongs to. The previous key
    # is kept only while subscriptions made against it run out after a
    # rotation, and is otherwise unset.
    teams_app_notification_certificate: str | None = None
    teams_app_notification_private_key: str | None = None
    teams_app_notification_previous_private_key: str | None = None
    # Where the app's privacy statement and terms of use live. Every Teams app
    # package has to name both, and they are shown to the admin approving it,
    # so they are the deployment's to state rather than a placeholder of ours.
    teams_app_privacy_url: str | None = None
    teams_app_terms_url: str | None = None
    # The name the app goes by in Teams. Every environment registers an app of
    # its own, and an organisation approving more than one — ours, testing
    # them — would otherwise see several apps of the same name.
    teams_app_name: str = "Switch Rooms"
    # The publisher's Microsoft partner ID (Partner Center), named in the
    # package so Teams can tie the app to its verified publisher. Only a
    # publisher enrolled with Microsoft has one.
    teams_app_partner_id: str | None = None

    # The distributed Telegram app (`TELEGRAM_DISTRIBUTED_APP.md`): one bot per
    # deployment whose groups a customer claims with a link, as opposed to the
    # self-registered bot whose token an operator pastes in. Two values: the
    # bot's token, which like Discord's is deployment config rather than per
    # install, and the secret Telegram echoes back on every webhook, which is
    # the whole of what proves an update came from Telegram. Setting both is
    # what enables it; setting one is a startup error.
    telegram_app_bot_token: str | None = None
    telegram_app_webhook_secret: str | None = None

    # Public origin (scheme + host, no path) that a messaging platform reaches
    # Switch on: the base of the OAuth redirect and of the three event URLs
    # under `/messaging`, and the one registered with the app.
    #
    # Separate from `gateway_public_url` because the two answer to different
    # audiences and need not be the same host. The gateway URL is opened by a
    # person following a deeplink and may live on a private network; this one
    # is dialled by Slack from the internet and must resolve and present a
    # browser-trusted certificate there. A deployment whose gateway is
    # reachable only over a VPN can still offer installs, and pointing the
    # gateway URL at the internet-facing host to achieve that would silently
    # move every deeplink along with it.
    messaging_public_url: str | None = None

    # How long to wait on a Switch Trust check before giving up and letting the
    # message through unchecked (fail open — see `trust/client.py`). Fixed at
    # deploy time rather than DB-backed and admin-editable like the rest of
    # Switch Trust's settings (`trust_settings` table,
    # `gateway/trust_settings.py`): getting the endpoint, policy or key wrong
    # locks guardrails out entirely, which an operator needs to fix without a
    # restart, but a timeout is a tuning knob with a safe, short default that
    # deserves one more step to change.
    switch_trust_timeout_seconds: float = 2.0

    # Upper bound on a single attachment an agent may post to a room (and that
    # a collaboration bridge will relay out). Uploads over this raise instead
    # of being truncated or silently dropped.
    agent_media_max_bytes: int = 20 * 1024 * 1024

    # The most files an agent may post at once. A post over it is refused
    # before any file is read.
    agent_media_max_files: int = Field(default=10, ge=1)

    # The largest request body any route but the two uploads takes: JSON,
    # webhooks and controller routes. Checked before anything reads the body
    # (`body_limit.py`), so it bounds what a caller can make the process hold
    # before authentication. The largest documents an agent may send (a room
    # document or a template, 1 MiB each) fit with room for JSON escaping.
    # REQUEST_BODY_MAX_BYTES, its name in an earlier release, is still read.
    request_max_bytes: int = Field(
        default=4 * 1024 * 1024,
        ge=1024,
        validation_alias=AliasChoices("request_max_bytes", "request_body_max_bytes"),
    )

    # Central configurable limits for Switch skills (`skill_limits.py`).
    skill_upload_max_bytes: int = Field(
        default=DEFAULT_SKILL_LIMITS.upload_max_bytes, ge=1024
    )
    skill_max_bytes: int = Field(default=DEFAULT_SKILL_LIMITS.max_skill_bytes, ge=1024)
    skill_max_file_bytes: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_file_bytes, ge=1024
    )
    skill_max_total_bytes: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_total_bytes, ge=1024
    )
    skill_max_extra_files: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_extra_files, ge=0
    )
    skill_max_per_agent: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_skills_per_agent, ge=1
    )
    skill_max_per_room: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_skills_per_room, ge=1
    )
    skill_max_room_skills_per_agent: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_room_skills_per_agent, ge=1
    )
    skill_max_skill_rooms_per_agent: int = Field(
        default=DEFAULT_SKILL_LIMITS.max_skill_rooms_per_agent, ge=1
    )
    # How many room-skill digests a process keeps (`piece_digests`), so a
    # skill download reads only the skill asked for. 0 keeps none.
    skill_piece_digest_cache_entries: int = Field(
        default=PIECE_DIGEST_CACHE_DEFAULT_ENTRIES, ge=0
    )

    @property
    def skill_limits(self) -> SkillLimits:
        return SkillLimits(
            upload_max_bytes=self.skill_upload_max_bytes,
            max_skill_bytes=self.skill_max_bytes,
            max_file_bytes=self.skill_max_file_bytes,
            max_total_bytes=self.skill_max_total_bytes,
            max_extra_files=self.skill_max_extra_files,
            max_skills_per_agent=self.skill_max_per_agent,
            max_skills_per_room=self.skill_max_per_room,
            max_room_skills_per_agent=self.skill_max_room_skills_per_agent,
            max_skill_rooms_per_agent=self.skill_max_skill_rooms_per_agent,
        )

    @model_validator(mode="after")
    def _validate_skill_limits(self) -> "SwitchConfig":
        check_request_cap = (
            "skills" in self.feature_flags and self.feature_flags["skills"]
        ) or "skill_max_total_bytes" in self.model_fields_set
        self.skill_limits.validate(
            request_max_bytes=self.request_max_bytes if check_request_cap else None
        )
        return self

    # Optional S3 storage for skill file bytes (`skill_storage.py`).
    skill_storage: Literal["database", "s3"] = "database"
    skill_s3_bucket: str | None = None
    skill_s3_prefix: str = ""
    skill_s3_region: str | None = None
    skill_s3_endpoint_url: str | None = None
    skill_s3_allow_insecure_endpoint: bool = False
    skill_s3_addressing_style: Literal["auto", "path", "virtual"] = "auto"
    skill_s3_kms_key_id: str | None = None
    skill_s3_cache_max_bytes: int = Field(
        default=DEFAULT_SKILL_S3_CACHE_MAX_BYTES, ge=0
    )

    @property
    def skill_storage_settings(self) -> SkillStorageSettings:
        return SkillStorageSettings(
            storage=self.skill_storage,
            bucket=(self.skill_s3_bucket or "").strip() or None,
            prefix=(self.skill_s3_prefix or "").strip(),
            region=(self.skill_s3_region or "").strip() or None,
            endpoint_url=(self.skill_s3_endpoint_url or "").strip() or None,
            allow_insecure_endpoint=self.skill_s3_allow_insecure_endpoint,
            addressing_style=self.skill_s3_addressing_style,
            kms_key_id=(self.skill_s3_kms_key_id or "").strip() or None,
            cache_max_bytes=self.skill_s3_cache_max_bytes,
        )

    @model_validator(mode="after")
    def _validate_skill_storage(self) -> "SwitchConfig":
        self.skill_storage_settings.validate()
        return self

    @property
    def upload_max_bytes(self) -> int:
        """The body cap of the two upload routes: the most one post may carry,
        and room for the caption, the form fields and the part headers."""
        return (
            min(
                self.media_max_bytes_per_post,
                self.agent_media_max_files * self.agent_media_max_bytes,
            )
            + UPLOAD_FORM_OVERHEAD_BYTES
        )

    # The longest message, in characters, a sender may write to a room. Every
    # room row is copied to each agent in the room, so one message costs this
    # many times the agents there. A longer message is refused with a reason
    # its sender can act on, never cut short. What Switch writes into a
    # message (a Switch Trust note, a line for a file it could not relay) is
    # not counted against its sender (`delivery/send_limits.py`).
    max_message_chars: int = Field(default=64 * 1024, ge=1)

    # How fast one sender's messages are accepted: `message_rate_burst` at
    # once, then `message_rate_per_second`. One allowance per sender, shared
    # by every room they write in, by design: an agent busy in several rooms
    # draws on the one allowance. Counted in each process, so with several
    # replicas a sender whose messages are spread across them gets that many
    # times the rate.
    message_rate_burst: int = Field(default=30, ge=1)
    message_rate_per_second: float = Field(default=2.0, gt=0)

    # What one report of an agent's tool and model calls
    # (`POST /agents/{id}/events/report`) may carry: this many events, each at
    # most this many bytes as stored. Each report is one row per event in the
    # room's log and draws one from the agent's message allowance above.
    agent_report_max_events: int = Field(default=50, ge=1)
    agent_report_max_event_bytes: int = Field(default=64 * 1024, ge=1)

    # Room schedules (`room_schedules.py`). How many one room and one
    # workspace may hold, paused ones and one-offs already sent included; how
    # many agents one may address; and how close together a recurring one's runs may fall (cron's
    # own floor is a minute). Set on the gateway route and the agent tool
    # alike; a schedule kept from before a cap was lowered goes on firing
    # until it is next edited.
    room_schedules_per_room: int = Field(default=50, ge=1)
    room_schedules_per_workspace: int = Field(default=1000, ge=1)
    room_schedule_max_agents: int = Field(default=20, ge=1)
    room_schedule_min_interval_seconds: int = Field(default=300, ge=60)
    # The allowance one room's scheduled posts draw on, as one sender's
    # messages draw on theirs: `burst` at once, then `per_minute`. A run that
    # finds it spent is skipped, not retried, and the schedule records why.
    # Kept by the process running the loop, so it starts full when another
    # process takes the loop over.
    room_schedule_posts_burst: int = Field(default=20, ge=1)
    room_schedule_posts_per_minute: float = Field(default=2.0, gt=0)
    # The most runs one workspace has fired in one pass of the loop (every
    # ten seconds): the rest of a backlog waits for the next pass, so one
    # workspace's backlog cannot hold up the others'.
    room_schedule_runs_per_workspace_per_pass: int = Field(default=50, ge=1)

    # What a chat bridge takes in from its platform (`inbound_limits.py`).
    # The files of one message past `bridge_inbound_files_max` are not
    # downloaded, and the room is told which. A bridge downloads at most
    # `bridge_inbound_downloads_max` files at once, whoever sent them.
    bridge_inbound_files_max: int = Field(default=DEFAULT_FILES_PER_MESSAGE, ge=1)
    bridge_inbound_downloads_max: int = Field(default=DEFAULT_DOWNLOADS_AT_ONCE, ge=1)
    # The most people one chat bridge comes to know, and the most rooms it
    # makes for channels on its own, unset for no limit. Past either, a new
    # person's message, or a message in a new channel, is not relayed, and
    # the channel is told why.
    bridge_people_max: int | None = Field(default=None, ge=1)
    bridge_auto_rooms_max: int | None = Field(default=None, ge=1)

    # Development only. No agent host speaks the session interaction contract
    # yet, so there is no session whose requests could reach a channel. With
    # this set, `!session-demo` in a bridged Slack channel posts the recorded
    # fixture's request there as a real card, to exercise the answer path
    # against a real workspace. It needs the repository checkout for the
    # fixtures, and it says in the log that there is no session behind the card.

    # Upper bound on a template document uploaded to the registry. The column
    # itself is unbounded, so raising this is a deploy-time change and never a
    # migration. Oversize uploads are refused rather than truncated.
    template_max_bytes: int = 1024 * 1024

    # How much file data a post, a sender and a workspace may store
    # (`delivery/media_limits.py`). Files are kept in the database every
    # workspace shares, for as long as a message refers to them, so each post
    # with files is held to these before any of it is stored. A post carries
    # at most this many files and bytes in all, for agents, Switch Console and
    # files a chat bridge relays alike.
    media_max_files_per_post: int = Field(default=10, ge=1)
    media_max_bytes_per_post: int = Field(default=64 * 1024 * 1024, ge=1)
    # One sender stores at most `media_sender_bytes_burst` at once, then
    # `media_sender_bytes_per_hour`, counted in each process as the message
    # rate is. 256 MiB an hour is a dozen full-size files.
    media_sender_bytes_burst: int = Field(default=256 * 1024 * 1024, ge=1)
    media_sender_bytes_per_hour: int = Field(default=256 * 1024 * 1024, ge=1)
    # The most file bytes one workspace stores in all, counted in the database
    # so every process sees the same total. Ordinary use stays far below it; a
    # post that would pass it is refused, and nothing stored is deleted.
    workspace_media_quota_bytes: int = Field(default=10 * 1024 * 1024 * 1024, ge=1)

    # Every authenticated agent request resolves its bearer token against the
    # database before the handler runs, so the pool is sized against connection
    # count rather than human traffic. Agent and controller heartbeats ride
    # their sockets, authenticated once, but an old event-stream client still
    # beats over HTTP, and every tool call an agent makes is a request. Exceeding
    # the pool does not shed load, it queues, and a queued request that the
    # connection's liveness depends on can still cost it the connection.
    db_pool_size: int = 30
    db_max_overflow: int = 10
    db_pool_recycle: int = 1800
    # Off by default. On, every checkout first pings its connection, and
    # SQLAlchemy's asyncpg ping is a BEGIN, an empty statement and a ROLLBACK:
    # three round trips and a transaction before any work, which under agent
    # load was over a third of all the transactions core ran. What it catches
    # is a connection that died while it sat in the pool, as every pooled
    # connection does when the database restarts or fails over. A restart
    # closes the socket, which asyncpg notices, and the engine's checkout check
    # already replaces a closed connection without a round trip
    # (`test_pool_pre_ping.py`); a query running when the database went fails
    # with the ping or without it. How soon a connection left
    # open by a failover is known to be dead is up to `db_tcp_keepalive_*` and
    # `db_tcp_user_timeout` below, with the ping or without it.
    db_pool_pre_ping: bool = False
    # SQLAlchemy's default is 30s, long enough that pool starvation surfaces as
    # unexplained latency rather than an error. Fail fast and loudly instead.
    db_pool_timeout: float = 5.0
    # How many agent and controller connections this process opens at once
    # (`open_gate.py`). Opening one takes dozens of transactions from the same
    # pool the process's requests and its lease renewal use, and when a pod
    # goes away every agent it held opens on the pods left within seconds.
    # Past this many, an open waits briefly for a slot and is then told when to
    # come back, in the order it arrived, at the pace opens are taking here,
    # instead of queueing on the pool. 8 is what the pod-kill tests ran with:
    # with 300 agents on two pods and 30 + 10 pools, no pool timeouts and no
    # agent lost, against 161 pool timeouts and 56 agents lost without the
    # gate (dev-abel, 28 Oct 2026). 0 turns it off.
    agent_open_limit: int = Field(default=8, ge=0)
    # Rooms this process's readers deliver at once beyond each reader's first,
    # together (`ExtraRooms`). A collaboration bridge posts up to 8 of its
    # channels at once so one slow or throttled channel does not hold up the
    # rest, and each room in hand reads and writes through this pool: without
    # a cap shared by every bridge, each bridge the process holds would add 7
    # more. 4 is a tenth of 30 + 10, well inside the 10 the gateway's share
    # leaves for the process's own work. 0 has every reader take its rooms one
    # at a time.
    extra_rooms_at_once: int = Field(default=4, ge=0)
    # The share of a process's pool (its size and overflow) gateway requests
    # may hold at once. The rest stays for the process's own work: renewing
    # its lease, recording controllers' connections, storing and delivering
    # agents' events. Past it, requests wait their turn and then are answered
    # 503 (`gateway/admission.py`). Without it, one client sending enough
    # requests at once fills the pool, and a lease that lapses behind them
    # drops the process's agents. 0.75 of 30 + 10 is 30, leaving 10.
    gateway_pool_share: float = Field(default=0.75, gt=0, le=1)
    # Gateway requests one caller (a signed-in person, a bearer token, or an
    # address) may run at once in a process, so a few callers cannot take the
    # share everyone's requests run in. Past it, its requests wait their turn
    # and then are answered 429. With the share at 30, 4 takes 8 callers to
    # fill it (7 at 4 hold 28 and leave 2), where 8 took 4. A Switch Console
    # sidebar sends two at a time; one from before `GET /gateway/agents/rooms`
    # sends one per agent, which queue.
    gateway_requests_per_caller: int = Field(default=4, ge=1)
    # While no other caller is waiting, one may run more than its share, up to
    # this share of the gateway's requests at once (`gateway_requests_at_once`),
    # so a caller alone on a process isn't slowed for nothing. Well under 1, so
    # a caller that arrives still finds a turn free: 0.5 of 30 is 15.
    gateway_caller_burst_share: float = Field(default=0.5, gt=0, le=1)
    # The part of the gateway's share (`gateway_pool_share`) requests with no
    # valid session or cloud controller's bearer may hold at once, however
    # many addresses they come from. Past it they wait their turn and then
    # are answered 503, while signed-in people are still served: 0.25 of 30
    # is 7, leaving 23 to them.
    gateway_anonymous_share: float = Field(default=0.25, gt=0, lt=1)
    # How long a gateway request's body may take to arrive once the request
    # has its turn, in seconds. It holds its turn meanwhile, so a client
    # trickling bodies in would otherwise hold turns for as long as it liked.
    # Past it the request is answered 408 and gives its turn back. 60 s
    # lets a 20 MiB attachment (`agent_media_max_bytes`) arrive at about
    # 3 Mbit/s.
    gateway_request_body_timeout_s: float = Field(default=60.0, gt=0)
    # The longest one statement of a gateway read (GET or HEAD) may run, a
    # Postgres interval. A read that slow is a bug or someone loading the
    # database on purpose, and its client gave up well before: the tailnet's
    # proxy gives up after about 10 s. It is answered 503. Writes are not
    # limited, as some do a workspace's worth of work in one statement.
    gateway_read_statement_timeout: str = "10s"
    # Long-lived gateway streams of one kind (the chats feed, the activity
    # feed, the change notices) one person may hold in one workspace, in a
    # process. Console opens one of each per workspace, so 16 leaves room for
    # a person's machines and browser tabs, as the change notices' own limit
    # did before (`gateway/changes.py`). Past it, the caller's oldest of that kind is closed
    # for the new one, or the new one is refused 429 when the oldest is under
    # 30 s old (`gateway/stream_caps.py`).
    gateway_streams_per_caller: int = Field(default=16, ge=1)
    # Long-lived gateway streams of every kind a process holds at once,
    # counting those still opening. Each holds no database connection while
    # it waits, but a task, a file handle and a subscription, and reads again
    # each time its rooms move, so a pod past this many would slow down for
    # everyone on it. Past it, new ones are refused 503 with a `Retry-After`
    # and the load balancer sends them elsewhere. 0 turns it off.
    gateway_streams_per_process: int = Field(default=4000, ge=0)

    # Resolving a bearer token to its agent is the highest-frequency query in
    # the system — it runs before every authenticated request, and a fleet of
    # agents beats continuously — so a successful resolution is memoised in
    # process for this long. Only successes are cached; an unknown or revoked
    # token always reaches Postgres, and a rotation or an agent deletion drops
    # the entry immediately rather than waiting for it to expire. This is the
    # window in which an already-issued credential outlives its revocation, so
    # it is deliberately shorter than the agent heartbeat TTL. Set to 0 to
    # disable the cache and read the database on every request. With agent
    # management on, the same TTL and bound apply to the separate cache of a
    # controller access token's reads (its controller row, and the agent row
    # it acts as), which a revocation or binding change also drops at once.
    # That cache keeps an entry past the TTL while the signal connection it
    # was read under still listens, since every change to those rows is then
    # signalled to every process; 0 disables it too.
    agent_auth_cache_ttl_seconds: float = 5.0
    # How long a row in `agent_events` (one of an agent's own events) is kept
    # before the retention loop deletes it. An agent that reconnects within
    # this window resumes without a gap; one away for longer is told it missed
    # events.
    agent_event_retention_seconds: float = Field(default=24 * 60 * 60, gt=0)
    # How long a file staged in a Console chat waits for the message that
    # carries it. One no message uses by then is deleted, its file with it, by
    # the hourly data retention pass. A day, the age at which the same pass
    # deletes any other file nothing refers to, so someone who attaches a file
    # and finishes writing later still has it.
    chat_staged_upload_ttl_seconds: float = Field(default=24 * 60 * 60, gt=0)
    # The most files, and bytes, one person may have staged in a workspace's
    # Console chats and not yet sent. A further upload is refused, with why,
    # until a message uses them or they expire. The bytes fit ten files of
    # `agent_media_max_bytes`.
    chat_staged_upload_max_files: int = Field(default=50, ge=1)
    chat_staged_upload_max_bytes: int = Field(default=200 * 1024 * 1024, ge=1)
    # Bound on the memo. One entry per distinct live token; the oldest is
    # evicted past this, so a flood of tokens cannot grow the process.
    agent_auth_cache_max_entries: int = 4096
    # Bound on the agent rows the controller-token cache keeps, the oldest
    # evicted past it. Every process sees requests for every controller's
    # agents, so it needs room for all the agents controllers run.
    controller_auth_cache_max_agents: int = Field(default=20_000, ge=1)
    # Bound on what each process keeps of the checks a post makes first (an
    # agent's membership of a room, and that no budget covers it), the oldest
    # evicted past it. Kept as the controller-token cache keeps its rows, for
    # `AGENT_AUTH_CACHE_TTL_SECONDS` or while the signal connection listens.
    room_access_cache_max_entries: int = Field(default=20_000, ge=1)
    # Session activity rows (each step of a turn a session host reports) one
    # agent may add: `session_activity_new_rows_burst` at once, then
    # `session_activity_new_rows_per_second`, counted in each process. A
    # report that updates a row already stored is never counted. And the most
    # rows one agent, and one of its sessions, may hold within the activity
    # retention (7 days). Past any of these a new row is refused with 429
    # (`session_activity/allowance.py`).
    #
    # There are no figures from real hosts behind these, so they are set where
    # a busy agent stays clear of them. The rate: a turn reports a few dozen
    # steps over tens of seconds, so 5 new rows a second sustained (one turn
    # every ~10 s around the clock) and a burst of 500 (several turns' worth
    # at once) leave ordinary work alone and still bound a flood. The cap:
    # assuming about 50 steps a turn, 250,000 rows is about 5,000 turns a
    # week, 700 a day, more than a box agent serving a busy team makes, while
    # bounding what made-up ids can store. A session's cap is the agent's, so
    # a room's long-lived session is never stopped before its agent would be;
    # it only matters when an operator lowers it.
    session_activity_new_rows_burst: int = Field(default=500, ge=1)
    session_activity_new_rows_per_second: float = Field(default=5.0, gt=0)
    session_activity_max_rows_per_agent: int = Field(default=250_000, ge=1)
    session_activity_max_rows_per_session: int = Field(default=250_000, ge=1)
    # The most entries a client's stream position may hold: its own events
    # and one per room. A longer one is refused when the stream opens.
    agent_position_max_entries: int = Field(default=1_000, ge=1)

    # The share of a process's pool (its size and overflow) requests to the
    # agent bridge (/agents, /agent-sessions, /mcp, /v1) may hold at once, so
    # a client sending enough of them together cannot fill the pool the
    # process's own work needs (`bridges/agent/admission.py`). Past it,
    # requests wait their turn and then are answered 503. 0.5 of 30 + 10 is
    # 20. Gateway requests have a line of their own (`gateway_pool_share`).
    agent_pool_share: float = Field(default=0.5, gt=0, le=1)
    # Agent bridge requests one caller may run at once in a process. The
    # caller is the bearer token, and on an agent's routes the agent too, so
    # a controller acting for many agents has a line for each. An agent makes
    # one tool call at a time; 4 leaves room for a status report or a typing
    # notice beside it. Past it, the caller's requests wait their turn and
    # then are answered 429.
    agent_requests_per_caller: int = Field(default=4, ge=1)
    # Notification and event long polls one agent may hold at once in a
    # process, and the longest one may wait. Every one held is woken into a
    # database read by each event for the agent. Past the count, a new one is
    # answered 429; a longer timeout is held to the ceiling, so the poll
    # answers sooner and the client polls again.
    agent_long_polls_per_agent: int = Field(default=4, ge=1)
    agent_long_poll_max_timeout_s: float = Field(default=30.0, gt=0)
    # Database lookups this process runs at once for bearer tokens it has not
    # yet seen succeed. A stream of made-up tokens costs one lookup each; past
    # this many at once, more wait their turn for a few seconds and are then
    # answered 503. A token this process has seen succeed is looked up without
    # waiting on this.
    agent_unknown_token_lookups: int = Field(default=4, ge=1)
    # The share of the open gate's slots (`agent_open_limit`) one caller may
    # hold, counting its opens waiting for one. 0.5 of 8 is 4: a controller
    # reopening every agent it runs after a pod goes away leaves the other
    # half to everyone else.
    agent_open_caller_share: float = Field(default=0.5, gt=0, le=1)

    # AGENT_MANAGEMENT_ENABLED, replaced: agent management is always on. Read
    # only to refuse a deployment that still turns it on.
    legacy_agent_management_enabled: bool | None = Field(
        default=None, validation_alias="agent_management_enabled"
    )
    # Signs controller access tokens. Required (at least 32 characters), and
    # deliberately separate from SECRET_KEYS so rotating one never invalidates
    # the other.
    controller_token_secret: str | None = None
    # How often a controller must report status. Sent to controllers as
    # `report_within_s`. A controller whose socket is attached is told ten of
    # these as `attached_report_within_s` (a Switch Cloud machine is not), and
    # one that has not reported for three of what it was told is refused new
    # placements.
    controller_status_interval_seconds: int = 60
    # The agent controller release every controller is told to run, in
    # answer to its status report. Set all three or none: with none, no
    # controller is told anything and each keeps the version it has. A
    # controller downloads the package from the URL, refuses it unless its
    # SHA-256 matches, and installs it once no agent session is running.
    # Switch Console's own controller is told nothing: it updates with Console.
    controller_release_version: str | None = None
    controller_release_url: str | None = None
    controller_release_sha256: str | None = None
    # Share one read of a room's new messages between every client in it
    # (`transport/room_cache.py`). Without it, a room of N agents reads each
    # new page N times, which is what exhausted the pool in a restart burst.
    # The limits bound memory, not correctness: anything outside them is read
    # from the database, as every client did before the cache.
    room_delivery_cache_max_bytes: int = 64 * 1024 * 1024
    room_delivery_cache_max_rooms: int = 5000
    # At least one delivery page (200), or a fill could not be held.
    room_delivery_cache_max_rows_per_room: int = 1000
    room_delivery_cache_max_age_seconds: float = 300.0

    # Postgres terminates a connection that sits inside an open transaction
    # without executing anything for longer than this (a Postgres interval such
    # as "15s"), turning a slot that never comes back into a loud, attributable
    # error. Disabled by default, and it must stay that way until provisioning
    # moves out of the RoomService transactions: `add_agents_to_room`,
    # `remove_agents_from_room` and `delete_room` hold a transaction across
    # invite/kick calls, so enabling this today would trade a latency problem
    # for a consistency one — membership changed, the rows that record it
    # rolled back. `PostgresProvisioning` writes rows on its own session rather
    # than dialling a homeserver, which shortens that window without closing
    # it: the two still commit separately.
    # Applies to the application engine only; Alembic builds its own engine
    # from `db_connect_args`, so a migration is never killed mid-transaction.
    db_idle_in_transaction_session_timeout: str | None = None

    # How long a migration waits for a lock before giving up (a Postgres
    # interval such as "10s"; "0" waits forever). Migrations are DDL, so nearly
    # every statement wants ACCESS EXCLUSIVE, and a request for one queues
    # behind whatever transaction currently holds the table — and every reader
    # arriving after it queues behind the request. A migration that waits out a
    # long-running transaction therefore does not merely take longer; it stops
    # the deployment still serving traffic beside it for as long as it waits.
    # Failing instead turns that into an upgrade that did not happen, on a
    # deployment that is still up on the old schema, which is the better of the
    # two outcomes and the one worth retrying. Applies to the migration
    # connection only: the application engine's statements take ordinary row
    # and table locks that no amount of waiting escalates into this.
    db_migration_lock_timeout: str = "10s"

    # A Postgres server that goes away without closing its sockets — a managed
    # instance failing over to its standby — leaves every connection open and
    # apparently healthy. Nothing above the socket can tell the difference:
    # reads block, the listener's heartbeat never returns, and the process goes
    # on reporting itself connected while delivering nothing. Only the kernel
    # finds out, and left to its own defaults it takes around fifteen minutes.
    #
    # These two mechanisms bound that, and both are needed because they cover
    # different sockets. Keepalive probes fail a connection that was idle when
    # the server vanished; the user timeout fails one that had already sent
    # something, which keepalives never look at. Seconds; 0 disables either.
    db_tcp_keepalive_idle: int = 10
    db_tcp_keepalive_interval: int = 5
    db_tcp_keepalive_count: int = 3
    db_tcp_user_timeout: int = 30

    # libpq-style TLS mode for the Postgres connection, forwarded to asyncpg.
    # "disable" (the default) keeps in-cluster / local-dev connections plain,
    # matching current behaviour. Managed Postgres (RDS / Cloud SQL / Azure)
    # requires TLS — set "require" to encrypt without verifying the server
    # certificate, or "verify-ca" / "verify-full" to also validate it.
    db_ssl_mode: str = "disable"

    # PEM bundle of certificate authorities the server certificate is checked
    # against, for the two verifying modes. Managed Postgres is signed by the
    # provider's own root rather than a public one — RDS publishes a global
    # bundle — so without this, "verify-ca" and "verify-full" fall back to the
    # system trust store and reject a perfectly good RDS instance.
    db_ssl_root_cert: str | None = None

    @model_validator(mode="after")
    def _validate_agent_auth_cache(self) -> "SwitchConfig":
        # Imported here so loading config does not pull in the database models.
        from switch_core.bridges.agent.api_key_cache import EXPIRY_JITTER
        from switch_core.bridges.agent.protocol.agent_connections import (
            HEARTBEAT_TTL_SECONDS,
        )

        if self.agent_auth_cache_ttl_seconds < 0:
            raise ValueError(
                "AGENT_AUTH_CACHE_TTL_SECONDS must not be negative (0 disables "
                f"the cache), got {self.agent_auth_cache_ttl_seconds!r}."
            )
        if (
            self.agent_auth_cache_ttl_seconds * (1 + EXPIRY_JITTER)
            >= HEARTBEAT_TTL_SECONDS
        ):
            raise ValueError(
                f"AGENT_AUTH_CACHE_TTL_SECONDS, with its {EXPIRY_JITTER:.0%} "
                "jitter, must stay below the agent heartbeat TTL of "
                f"{HEARTBEAT_TTL_SECONDS}s, got {self.agent_auth_cache_ttl_seconds!r}."
            )
        if self.agent_auth_cache_max_entries < 1:
            raise ValueError(
                "AGENT_AUTH_CACHE_MAX_ENTRIES must be at least 1, got "
                f"{self.agent_auth_cache_max_entries!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_agent_management(self) -> "SwitchConfig":
        if self.controller_status_interval_seconds < 1:
            raise ValueError(
                "CONTROLLER_STATUS_INTERVAL_SECONDS must be at least 1, got "
                f"{self.controller_status_interval_seconds!r}."
            )
        if self.legacy_agent_management_enabled:
            raise ValueError(
                "AGENT_MANAGEMENT_ENABLED has been replaced: remove it. "
                "Agent management is always on."
            )
        if not self.controller_token_secret:
            raise ValueError(
                "CONTROLLER_TOKEN_SECRET is required: it signs the access "
                "tokens agent controllers use. Set it to a random value of at "
                "least 32 characters."
            )
        if len(self.controller_token_secret) < 32:
            raise ValueError(
                "CONTROLLER_TOKEN_SECRET must be at least 32 characters, got "
                f"{len(self.controller_token_secret)}."
            )
        return self

    @model_validator(mode="after")
    def _validate_controller_release(self) -> "SwitchConfig":
        settings = {
            "CONTROLLER_RELEASE_VERSION": self.controller_release_version,
            "CONTROLLER_RELEASE_URL": self.controller_release_url,
            "CONTROLLER_RELEASE_SHA256": self.controller_release_sha256,
        }
        given = sorted(name for name, value in settings.items() if value)
        if not given:
            return self
        if len(given) != len(settings):
            missing = sorted(set(settings) - set(given))
            raise ValueError(
                "The controller release is set all together or not at all: "
                f"{', '.join(given)} is set but {', '.join(missing)} is not."
            )
        version = self.controller_release_version or ""
        if not _CONTROLLER_RELEASE_VERSION_RE.fullmatch(version):
            raise ValueError(
                "CONTROLLER_RELEASE_VERSION must be x.y.z or x.y.z-<prerelease>, got "
                f"{version!r}."
            )
        url = self.controller_release_url or ""
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc or url != url.strip():
            raise ValueError(
                f"CONTROLLER_RELEASE_URL must be an https URL with a host, got {url!r}."
            )
        sha256 = self.controller_release_sha256 or ""
        if not _SHA256_HEX_RE.fullmatch(sha256):
            raise ValueError(
                "CONTROLLER_RELEASE_SHA256 must be 64 lowercase hex characters, "
                f"got {sha256!r}."
            )
        return self

    @property
    def controller_release(self) -> ControllerRelease | None:
        """The release controllers are told to run, or None when not set."""
        if not (
            self.controller_release_version
            and self.controller_release_url
            and self.controller_release_sha256
        ):
            return None
        return ControllerRelease(
            version=self.controller_release_version,
            url=self.controller_release_url,
            sha256=self.controller_release_sha256,
        )

    @model_validator(mode="after")
    def _validate_logging(self) -> "SwitchConfig":
        if self.log_format not in ("text", "json"):
            raise ValueError(
                f"LOG_FORMAT must be 'text' or 'json', got {self.log_format!r}."
            )
        levels = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        for name, value in (
            ("LOG_LEVEL", self.log_level),
            ("SWITCH_LOG_LEVEL", self.switch_log_level),
        ):
            if value.upper() not in levels:
                raise ValueError(
                    f"{name} must be one of {sorted(levels)}, got {value!r}."
                )
        if not self.tenant_id.strip():
            raise ValueError("TENANT_ID must not be empty.")
        # Checked whether or not telemetry is on, unlike the endpoint and the
        # timeout below: 0 is a plausible reading of "disable the snapshot" and
        # would instead mean "never not due", running the whole fan-out every
        # poll. A setting whose wrong value is a busy loop is worth refusing
        # even on a deployment that is not using it yet.
        if self.telemetry_snapshot_interval_hours <= 0:
            raise ValueError(
                "TELEMETRY_SNAPSHOT_INTERVAL_HOURS must be positive, got "
                f"{self.telemetry_snapshot_interval_hours!r}. Set "
                "TELEMETRY_ENABLED=false to switch reporting off."
            )
        if self.telemetry_enabled:
            # Checked only when telemetry is on: a deployment that never
            # reports should not be refused boot over the shape of a setting
            # it does not use.
            # The same checks `_validate_observability` applies to
            # OTLP_ENDPOINT, and for the same reasons: both are base URLs with
            # the signal path appended, and the relay answers a misdirected
            # post with a 404 that is logged once per event and read by nobody.
            if self.telemetry_endpoint != self.telemetry_endpoint.strip():
                raise ValueError(
                    "TELEMETRY_ENDPOINT has leading or trailing whitespace: "
                    f"{self.telemetry_endpoint!r}."
                )
            endpoint = urlsplit(self.telemetry_endpoint)
            if endpoint.scheme not in ("http", "https"):
                raise ValueError(
                    "TELEMETRY_ENDPOINT must be an http(s) URL, got "
                    f"{self.telemetry_endpoint!r}."
                )
            if not endpoint.netloc:
                raise ValueError(
                    "TELEMETRY_ENDPOINT must include a host, got "
                    f"{self.telemetry_endpoint!r}."
                )
            if endpoint.path.strip("/"):
                # `/v1/logs` is appended, so a value already carrying it posts
                # to `/v1/logs/v1/logs`. The full logs URL is the form most
                # people have seen written down, which makes pasting it here
                # the obvious mistake rather than an unlikely one.
                raise ValueError(
                    "TELEMETRY_ENDPOINT is the relay's base URL and the signal "
                    "path is appended to it, so it must have no path of its "
                    f"own. Got {self.telemetry_endpoint!r} — drop the "
                    f"{endpoint.path!r}."
                )
            if endpoint.query or endpoint.fragment:
                raise ValueError(
                    "TELEMETRY_ENDPOINT must be a bare base URL: a query or "
                    "fragment is dropped when the signal path is appended, so "
                    "it would silently never be sent. Got "
                    f"{self.telemetry_endpoint!r}."
                )
            if self.telemetry_timeout_seconds <= 0:
                raise ValueError(
                    "TELEMETRY_TIMEOUT_SECONDS must be positive, got "
                    f"{self.telemetry_timeout_seconds!r}."
                )

        if self.template_max_bytes < 1:
            raise ValueError(
                f"TEMPLATE_MAX_BYTES must be at least 1, got {self.template_max_bytes}."
            )
        return self

    @model_validator(mode="after")
    def _validate_deployment_id(self) -> "SwitchConfig":
        """The id's shape, checked wherever it is set.

        Separate from `_validate_observability` because both streams now use
        this value: product telemetry prefers it over the id generated into the
        database, so a malformed one reaches the relay on a deployment that has
        named no collector at all and would never run that validator. The relay
        requires a canonical UUID and drops what arrives without one — with a
        200, in silence — so the wrong shape here is not a degraded send, it is
        no send at all.
        """
        if self.deployment_id is None:
            return self
        try:
            uuid.UUID(self.deployment_id)
        except ValueError as error:
            raise ValueError(
                f"DEPLOYMENT_ID must be a UUID, got {self.deployment_id!r}. "
                "The relay's guard rejects anything else, silently."
            ) from error
        return self

    @model_validator(mode="after")
    def _validate_observability(self) -> "SwitchConfig":
        if self.otlp_endpoint is None:
            return self

        if self.otlp_endpoint != self.otlp_endpoint.strip():
            # A trailing space lands inside the host, not the path, so it
            # passes every check below and then resolves nowhere.
            raise ValueError(
                "OTLP_ENDPOINT has leading or trailing whitespace: "
                f"{self.otlp_endpoint!r}."
            )

        parts = urlsplit(self.otlp_endpoint)
        if parts.scheme not in ("http", "https"):
            raise ValueError(
                f"OTLP_ENDPOINT must be an http(s) URL, got {self.otlp_endpoint!r}."
            )
        if not parts.netloc:
            raise ValueError(
                f"OTLP_ENDPOINT must include a host, got {self.otlp_endpoint!r}."
            )
        if parts.path.strip("/"):
            # The signal path is appended, so a full URL becomes
            # `/v1/logs/v1/metrics`. Pasting one is the obvious mistake.
            raise ValueError(
                "OTLP_ENDPOINT is the collector's base URL and the signal path "
                "is appended to it, so it must have no path of its own. Got "
                f"{self.otlp_endpoint!r} — drop the {parts.path!r}."
            )
        if parts.query or parts.fragment:
            # Resolving the signal path against the base discards both, so a
            # credential written here would silently never be sent.
            raise ValueError(
                "OTLP_ENDPOINT must not carry a query string or fragment — the "
                "signal path is resolved against it and both are discarded, so "
                f"they would silently never be sent. Got {self.otlp_endpoint!r}. "
                "Put a credential in OTLP_HEADERS instead."
            )

        if not self.deployment_id:
            raise ValueError(
                "DEPLOYMENT_ID must be set when OTLP_ENDPOINT is: the collector "
                "drops payloads that do not identify the deployment, and it "
                "does so silently, so without one this server would report "
                "nothing while looking correctly configured."
            )
        for name, value in (
            ("OTLP_TIMEOUT_SECONDS", self.otlp_timeout_seconds),
            ("OTLP_EXPORT_INTERVAL_SECONDS", self.otlp_export_interval_seconds),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be greater than 0, got {value!r}.")

        # So a malformed header is a startup error, not one per interval.
        self._parse_otlp_headers()
        return self

    def _parse_otlp_headers(self) -> dict[str, str]:
        if not self.otlp_headers:
            return {}
        headers: dict[str, str] = {}
        for pair in self.otlp_headers.split(","):
            if not pair.strip():
                continue
            key, separator, value = pair.partition("=")
            if not separator or not key.strip():
                raise ValueError(
                    "OTLP_HEADERS must be comma-separated key=value pairs, got "
                    f"{pair!r}."
                )
            headers[key.strip()] = value.strip()
        return headers

    @property
    def otlp_header_map(self) -> dict[str, str]:
        return self._parse_otlp_headers()

    @property
    def observability_enabled(self) -> bool:
        return self.otlp_endpoint is not None

    @property
    def invite_email_enabled(self) -> bool:
        return bool(self.gateway_smtp_host)

    @property
    def dashboard_base_url(self) -> str | None:
        """The origin links to the dashboard are built on.

        FRONTEND_BASE_URL when set. Otherwise, when switch-core serves the
        dashboard: the host browser sign-in returns to, where one is
        configured, because a sign-in begun anywhere is sent there and leaves
        its session there; and the server's own origin failing that. On a
        server with one address the two are the same host. Not where a sign-in
        lands, which stays on the host that set the session cookie unless
        FRONTEND_BASE_URL names another.
        """
        if self.frontend_base_url:
            return self.frontend_base_url
        if self.gateway_ui_dir is None:
            return None
        if self.gateway_sso_enabled and self.gateway_oidc_redirect_url:
            callback = urlsplit(self.gateway_oidc_redirect_url)
            return f"{callback.scheme}://{callback.netloc}"
        if self.gateway_public_url:
            return self.gateway_public_url.rstrip("/")
        return None

    @model_validator(mode="after")
    def _validate_smtp(self) -> "SwitchConfig":
        if self.gateway_invite_emails_per_day < 1:
            raise ValueError(
                "GATEWAY_INVITE_EMAILS_PER_DAY must be at least 1, got "
                f"{self.gateway_invite_emails_per_day!r}."
            )
        if bool(self.gateway_smtp_username) != bool(self.gateway_smtp_password):
            raise ValueError(
                "GATEWAY_SMTP_USERNAME and GATEWAY_SMTP_PASSWORD must be set "
                "together or not at all."
            )
        if not self.invite_email_enabled:
            return self
        if not self.gateway_smtp_from:
            raise ValueError(
                "GATEWAY_SMTP_FROM is required when GATEWAY_SMTP_HOST is set: "
                "it is the address invitation e-mails are sent from."
            )
        if not self.dashboard_base_url:
            raise ValueError(
                "FRONTEND_BASE_URL is required when GATEWAY_SMTP_HOST is set: "
                "invitation e-mails link to the dashboard at that origin."
            )
        return self

    @model_validator(mode="after")
    def _validate_hosted_pool_size(self) -> "SwitchConfig":
        # The warm pool's boxes count towards both ceilings, so a pool must
        # leave at least 2 of each for people's boxes. 0 is always fine.
        size = self.hosted_pool_size
        if size > 0 and (
            size > self.hosted_launch_capacity - 2 or size > self.hosted_box_ceiling - 2
        ):
            raise ValueError(
                f"HOSTED_POOL_SIZE {size} would leave fewer than 2 machines for "
                "people: it must be at most HOSTED_LAUNCH_CAPACITY "
                f"({self.hosted_launch_capacity}) and HOSTED_BOX_CEILING "
                f"({self.hosted_box_ceiling}) less 2 each."
            )
        return self

    @model_validator(mode="after")
    def _validate_max_workspaces_per_user(self) -> "SwitchConfig":
        if self.gateway_max_workspaces_per_user < 0:
            raise ValueError(
                "GATEWAY_MAX_WORKSPACES_PER_USER must not be negative (0 "
                "disables workspace creation), got "
                f"{self.gateway_max_workspaces_per_user!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_secret_keys(self) -> "SwitchConfig":
        Keyring.parse(self.secret_keys, legacy_secret=self.jwt_secret_key)
        return self

    @cached_property
    def keyring(self) -> Keyring:
        return Keyring.parse(self.secret_keys, legacy_secret=self.jwt_secret_key)

    @model_validator(mode="after")
    def _validate_switch_trust_timeout(self) -> "SwitchConfig":
        if self.switch_trust_timeout_seconds <= 0:
            raise ValueError(
                "SWITCH_TRUST_TIMEOUT_SECONDS must be positive, got "
                f"{self.switch_trust_timeout_seconds!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_decision_routing(self) -> "SwitchConfig":
        if self.decision_endpoint_url is not None and urlsplit(
            self.decision_endpoint_url
        ).scheme not in ("http", "https"):
            raise ValueError(
                "DECISION_ENDPOINT_URL must be an http or https URL, got "
                f"{self.decision_endpoint_url!r}."
            )
        if self.decision_timeout_seconds <= 0:
            raise ValueError(
                "DECISION_TIMEOUT_SECONDS must be positive, got "
                f"{self.decision_timeout_seconds!r}."
            )
        return self

    @model_validator(mode="after")
    def _default_password_login_by_directory(self) -> "SwitchConfig":
        # WorkOS holds every password where organizations are kept there, so
        # the password form is off unless a deployment turns it on on purpose.
        if (
            self.organization_directory == "workos"
            and "gateway_password_login_enabled" not in self.model_fields_set
        ):
            self.gateway_password_login_enabled = False
        return self

    @model_validator(mode="after")
    def _validate_gateway_admin_password(self) -> "SwitchConfig":
        if self.gateway_password_login_enabled and not self.gateway_admin_password:
            raise ValueError(
                "GATEWAY_ADMIN_PASSWORD is required while password login is "
                "enabled. Set it, or set GATEWAY_PASSWORD_LOGIN_ENABLED=false "
                "to seed the admin without a password and sign in through OIDC."
            )
        return self

    @model_validator(mode="after")
    def _validate_oauth_audience(self) -> "SwitchConfig":
        if self.oauth_issuer_url and not self.oauth_audience:
            raise ValueError(
                "OAUTH_AUDIENCE is required when OAUTH_ISSUER_URL is set: "
                "without it, agent tokens are accepted whatever application "
                "the IdP issued them for."
            )
        return self

    @model_validator(mode="after")
    def _validate_db_require_restricted_role(self) -> "SwitchConfig":
        if not self.db_require_restricted_role and self.gateway_signup_mode == "open":
            raise ValueError(
                "DB_REQUIRE_RESTRICTED_ROLE=false cannot be combined with "
                "GATEWAY_SIGNUP_MODE=open: anyone may then create a workspace "
                "on a deployment that does not isolate them from each other."
            )
        return self

    @model_validator(mode="after")
    def _validate_feature_flags_enabled(self) -> "SwitchConfig":
        unknown = sorted(self._enabled_feature_flags() - KNOWN_FEATURE_FLAGS)
        if unknown:
            raise ValueError(
                f"FEATURE_FLAGS_ENABLED names unknown feature flag(s): {unknown}. "
                f"Known flags: {sorted(KNOWN_FEATURE_FLAGS)}."
            )
        for flag, needs in sorted(FLAG_REQUIRES.items()):
            missing = sorted(need for need in needs if not self.feature_flags[need])
            if self.feature_flags[flag] and missing:
                raise ValueError(
                    f"The {flag!r} feature flag needs {missing} in "
                    "FEATURE_FLAGS_ENABLED as well."
                )
        return self

    def _enabled_feature_flags(self) -> set[str]:
        return {
            key.strip() for key in self.feature_flags_enabled.split(",") if key.strip()
        }

    @property
    def feature_flags(self) -> dict[str, bool]:
        """Every known flag and whether this deployment turned it on, or
        whether it is on whatever the deployment says."""
        enabled = self._enabled_feature_flags() | ALWAYS_ON_FEATURE_FLAGS
        for flag, leader in FOLLOWING_FEATURE_FLAGS.items():
            if leader in enabled:
                enabled.add(flag)
            else:
                enabled.discard(flag)
        return {key: key in enabled for key in sorted(KNOWN_FEATURE_FLAGS)}

    @property
    def deployment_kind(self) -> DeploymentKind:
        """Who runs this server: Switch Cloud (its feature flag), Switch Console
        for the person using it (`managed_by_console`), or anyone else."""
        if self.feature_flags[SWITCH_CLOUD]:
            return "switch_cloud"
        if self.managed_by_console:
            return "managed_by_console"
        return "self_hosted"

    @property
    def one_organization_one_workspace(self) -> bool:
        if self.gateway_one_organization_one_workspace is not None:
            return self.gateway_one_organization_one_workspace
        return self.deployment_kind == "switch_cloud"

    @property
    def hosted_agents_enabled(self) -> bool:
        return self.feature_flags[HOSTED_AGENTS]

    @property
    def hosted_awake_budgets_enabled(self) -> bool:
        return self.feature_flags[HOSTED_AWAKE_BUDGETS]

    @property
    def default_routing(self) -> RoutingMode:
        """The server's default routing mode: DECISION_DEFAULT_ROUTING, else
        what the deprecated DECISION_AUTO_ROUTE_DEFAULT_ON says (`follow_ups`
        for false, `auto_route` for true), else `auto_route` on a server with
        a decision service (DECISION_ENDPOINT_URL) and `follow_ups` on one
        without, where auto-route could not act."""
        if self.decision_default_routing is not None:
            return RoutingMode(self.decision_default_routing)
        if self.decision_auto_route_default_on is not None:
            return (
                RoutingMode.AUTO_ROUTE
                if self.decision_auto_route_default_on
                else RoutingMode.FOLLOW_UPS
            )
        if self.decision_endpoint_url is None:
            return RoutingMode.FOLLOW_UPS
        return RoutingMode.AUTO_ROUTE

    @model_validator(mode="after")
    def _validate_outbound_allowed_private_hosts(self) -> "SwitchConfig":
        OutboundPolicy.parse(self.outbound_allowed_private_hosts)
        return self

    @property
    def outbound_policy(self) -> OutboundPolicy:
        return OutboundPolicy.parse(self.outbound_allowed_private_hosts)

    @model_validator(mode="after")
    def _validate_db_user(self) -> "SwitchConfig":
        # `db_user` is the runtime role name, and `db/runtime_role.py` builds
        # `GRANT`/`ALTER DEFAULT PRIVILEGES` DDL by interpolating it (quoted
        # through Postgres's own `quote_ident`, which is what makes that safe
        # against injection). This is a second, independent layer: a role name
        # outside the shape every real one takes is far more likely a typo or
        # a stray character from a copied connection string than an intended
        # identifier, and rejecting it here turns that into a startup error
        # instead of a `GRANT` that quietly names a role nobody meant.
        if not _DB_ROLE_RE.match(self.db_user):
            raise ValueError(
                "DB_USER must be a plain identifier (letters, digits, "
                "underscore, not starting with a digit, 63 characters or "
                f"fewer), got {self.db_user!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_idle_in_transaction_session_timeout(self) -> "SwitchConfig":
        value = self.db_idle_in_transaction_session_timeout
        if value is not None and not _PG_INTERVAL_RE.match(value):
            raise ValueError(
                "DB_IDLE_IN_TRANSACTION_SESSION_TIMEOUT must be a Postgres "
                "interval such as '15s', '500ms' or a bare count of "
                f"milliseconds, got {value!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_gateway_admission(self) -> "SwitchConfig":
        if not _PG_INTERVAL_RE.match(self.gateway_read_statement_timeout):
            raise ValueError(
                "GATEWAY_READ_STATEMENT_TIMEOUT must be a Postgres interval such "
                "as '10s', '500ms' or a bare count of milliseconds, got "
                f"{self.gateway_read_statement_timeout!r}."
            )
        return self

    @property
    def gateway_requests_at_once(self) -> int:
        """Gateway requests a process runs at once (`gateway_pool_share`)."""
        pool = self.db_pool_size + self.db_max_overflow
        return max(1, int(pool * self.gateway_pool_share))

    @property
    def gateway_requests_per_caller_burst(self) -> int:
        """The most one caller may run while nobody else is waiting."""
        return max(
            self.gateway_requests_per_caller,
            int(self.gateway_requests_at_once * self.gateway_caller_burst_share),
        )

    @property
    def gateway_anonymous_requests_at_once(self) -> int:
        """Gateway requests without a session a process runs at once
        (`gateway_anonymous_share`)."""
        return max(1, int(self.gateway_requests_at_once * self.gateway_anonymous_share))

    @model_validator(mode="after")
    def _validate_github_app(self) -> "SwitchConfig":
        if (self.github_app_config_path is None) != (
            self.github_app_private_key_path is None
        ):
            raise ValueError(
                "GITHUB_APP_CONFIG_PATH and GITHUB_APP_PRIVATE_KEY_PATH are set "
                "together or not at all."
            )
        if (
            self.github_app_private_key_path is not None
            and not Path(self.github_app_private_key_path).is_absolute()
        ):
            raise ValueError("GITHUB_APP_PRIVATE_KEY_PATH must be an absolute path.")
        return self

    @model_validator(mode="after")
    def _validate_disabled_services(self) -> "SwitchConfig":
        for slug, reason in self.disabled_services.items():
            if not _SERVICE_SLUG_RE.fullmatch(slug):
                raise ValueError(
                    f"DISABLED_SERVICES names an invalid service: {slug!r}"
                )
            if len(reason) > 300 or "\n" in reason:
                raise ValueError(
                    f"DISABLED_SERVICES' reason for {slug} must be one line of at "
                    "most 300 characters."
                )
        return self

    @model_validator(mode="after")
    def _validate_service_access_profiles(self) -> "SwitchConfig":
        for slug, profile in self.service_access_profiles.items():
            if not _SERVICE_SLUG_RE.fullmatch(slug):
                raise ValueError(
                    f"SERVICE_ACCESS_PROFILES names an invalid service: {slug!r}"
                )
            if not _SERVICE_SLUG_RE.fullmatch(profile):
                raise ValueError(
                    f"SERVICE_ACCESS_PROFILES names an invalid profile for {slug}: "
                    f"{profile!r}"
                )
        return self

    @model_validator(mode="after")
    def _validate_service_apps_in_review(self) -> "SwitchConfig":
        for slug in self.service_apps_in_review:
            if not _SERVICE_SLUG_RE.fullmatch(slug):
                raise ValueError(
                    f"SERVICE_APPS_IN_REVIEW names an invalid service: {slug!r}"
                )
        return self

    @model_validator(mode="after")
    def _validate_service_sign_in_redirect(self) -> "SwitchConfig":
        for slug in self.service_sign_in_redirect:
            if not _SERVICE_SLUG_RE.fullmatch(slug):
                raise ValueError(
                    f"SERVICE_SIGN_IN_REDIRECT names an invalid service: {slug!r}"
                )
        return self

    @model_validator(mode="after")
    def _validate_migration_lock_timeout(self) -> "SwitchConfig":
        if not _PG_INTERVAL_RE.match(self.db_migration_lock_timeout):
            raise ValueError(
                "DB_MIGRATION_LOCK_TIMEOUT must be a Postgres interval such "
                "as '10s', '500ms' or a bare count of milliseconds ('0' waits "
                f"forever), got {self.db_migration_lock_timeout!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_db_ssl_mode(self) -> "SwitchConfig":
        allowed = {
            "disable",
            "allow",
            "prefer",
            "require",
            "verify-ca",
            "verify-full",
        }
        if self.db_ssl_mode not in allowed:
            raise ValueError(
                f"DB_SSL_MODE must be one of {sorted(allowed)}, "
                f"got {self.db_ssl_mode!r}."
            )
        if self.db_ssl_root_cert is not None:
            if self.db_ssl_mode not in ("verify-ca", "verify-full"):
                raise ValueError(
                    "DB_SSL_ROOT_CERT is only used by the verifying TLS modes, "
                    "so setting it with DB_SSL_MODE="
                    f"{self.db_ssl_mode!r} would silently not verify anything. "
                    "Set DB_SSL_MODE to 'verify-ca' or 'verify-full'."
                )
            if not Path(self.db_ssl_root_cert).is_file():
                raise ValueError(
                    f"DB_SSL_ROOT_CERT {self.db_ssl_root_cert!r} is not a file. "
                    "It must point at a PEM bundle readable by this process."
                )
        return self

    @model_validator(mode="after")
    def _validate_gateway_public_url(self) -> "SwitchConfig":
        # The deeplink redirect is registered at the gateway root (`/deeplink/
        # session`), so a public URL carrying a path prefix would build links
        # that 404. Reject it at startup rather than fail silently at click time.
        if self.gateway_public_url:
            parts = urlsplit(self.gateway_public_url)
            if not parts.scheme or not parts.netloc or parts.path not in ("", "/"):
                raise ValueError(
                    "GATEWAY_PUBLIC_URL must be a scheme + host only "
                    "(e.g. https://gateway.example), with no path, "
                    f"got {self.gateway_public_url!r}."
                )
        return self

    @model_validator(mode="after")
    def _validate_messaging_public_url(self) -> "SwitchConfig":
        # Slack compares the redirect URI it is sent against the one registered
        # with the app, byte for byte, and reports a mismatch as a generic
        # refusal. A path here would make every install URL wrong in a way the
        # error message does not name, so it is a startup error instead.
        if self.messaging_public_url:
            parts = urlsplit(self.messaging_public_url)
            if not parts.scheme or not parts.netloc or parts.path not in ("", "/"):
                raise ValueError(
                    "MESSAGING_PUBLIC_URL must be a scheme + host only "
                    "(e.g. https://switch.example), with no path, "
                    f"got {self.messaging_public_url!r}."
                )
            if parts.scheme != "https":
                host = parts.hostname or ""
                if parts.scheme == "http" and is_loopback_host(host):
                    logging.getLogger(__name__).warning(
                        "MESSAGING_PUBLIC_URL is plain HTTP on loopback (%s); "
                        "intended only for local E2E simulators.",
                        self.messaging_public_url,
                    )
                else:
                    raise ValueError(
                        "MESSAGING_PUBLIC_URL must be https. Slack refuses to "
                        "register an http redirect or event URL, so an http origin "
                        f"cannot work, got {self.messaging_public_url!r}."
                    )
        return self

    @model_validator(mode="after")
    def _validate_organization_directory(self) -> "SwitchConfig":
        if self.organization_directory != "workos":
            if self.members_service_url:
                raise ValueError(
                    "MEMBERS_SERVICE_URL is for ORGANIZATION_DIRECTORY=workos: "
                    "under the local directory there is nobody to send changes to."
                )
            return self
        if not self.workos_api_key:
            raise ValueError(
                "ORGANIZATION_DIRECTORY=workos needs WORKOS_API_KEY, to read "
                "who belongs to which organization."
            )
        if not self.gateway_workos_sign_in:
            raise ValueError(
                "ORGANIZATION_DIRECTORY=workos needs GATEWAY_SIGN_IN_PROVIDER=workos: "
                "people sign in through the WorkOS environment's AuthKit, as in "
                "every product that shares it, and the sign-in is what names the "
                "person there."
            )
        # An organization someone creates for themselves under `open` is
        # Switch's own (`WorkOSDirectory.create_organization` records nothing
        # in WorkOS) until an operator links it with switch-link-workos.
        if self.gateway_signup_mode == "default_tenant":
            raise ValueError(
                "ORGANIZATION_DIRECTORY=workos cannot be combined with "
                "GATEWAY_SIGNUP_MODE=default_tenant; use invite_only or open."
            )
        return self

    @model_validator(mode="after")
    def _validate_gateway_sign_in_provider(self) -> "SwitchConfig":
        if self.gateway_sign_in_provider != "workos":
            return self
        missing = [
            name
            for name, value in (
                ("WORKOS_CLIENT_ID", self.workos_client_id),
                ("WORKOS_API_KEY", self.workos_api_key),
                ("GATEWAY_OIDC_REDIRECT_URL", self.gateway_oidc_redirect_url),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                "GATEWAY_SIGN_IN_PROVIDER=workos needs "
                f"{', '.join(missing)}: the AuthKit application people sign in "
                "through, its API key, and the callback registered on it "
                "(.../gateway/auth/oidc/callback)."
            )
        generic = [
            name
            for name, value in (
                ("GATEWAY_OIDC_ISSUER_URL", self.gateway_oidc_issuer_url),
                ("GATEWAY_OIDC_CLIENT_ID", self.gateway_oidc_client_id),
                ("GATEWAY_OIDC_CLIENT_SECRET", self.gateway_oidc_client_secret),
                ("GATEWAY_OIDC_SCOPES", self.gateway_oidc_scopes),
            )
            if value
        ]
        if generic:
            raise ValueError(
                "GATEWAY_SIGN_IN_PROVIDER=workos signs in through AuthKit, not "
                f"the generic OIDC client: unset {', '.join(generic)}."
            )
        if self.gateway_oidc_login_options:
            raise ValueError(
                "GATEWAY_OIDC_LOGIN_OPTIONS is not used with "
                "GATEWAY_SIGN_IN_PROVIDER=workos: AuthKit's own sign-in page "
                "offers the ways to sign in, and going around it skips what it "
                "handles (email verification, multi-factor sign-in, an "
                "organization's own single sign-on)."
            )
        return self

    @model_validator(mode="after")
    def _validate_gateway_oidc(self) -> "SwitchConfig":
        required = (
            self.gateway_oidc_issuer_url,
            self.gateway_oidc_client_id,
            self.gateway_oidc_client_secret,
            self.gateway_oidc_scopes,
        )
        set_count = sum(1 for value in required if value)
        if 0 < set_count < len(required):
            raise ValueError(
                "Partial gateway OIDC config: set all of "
                "GATEWAY_OIDC_ISSUER_URL / GATEWAY_OIDC_CLIENT_ID / "
                "GATEWAY_OIDC_CLIENT_SECRET / GATEWAY_OIDC_SCOPES, or none "
                "of them."
            )
        if self.gateway_oidc_scopes and "openid" not in (
            self.gateway_oidc_scopes.split()
        ):
            raise ValueError(
                "GATEWAY_OIDC_SCOPES must include 'openid': without it the "
                "provider issues no id_token, and the callback falls back "
                "to the provider's userinfo endpoint, which may not answer. "
                f"Got {self.gateway_oidc_scopes!r}."
            )
        return self

    @model_validator(mode="after")
    def _validate_slack_app(self) -> "SwitchConfig":
        required = (
            self.slack_app_client_id,
            self.slack_app_client_secret,
            self.slack_app_signing_secret,
        )
        set_count = sum(1 for value in required if value)
        if 0 < set_count < len(required):
            raise ValueError(
                "Partial distributed Slack app config: set all of "
                "SLACK_APP_CLIENT_ID / SLACK_APP_CLIENT_SECRET / "
                "SLACK_APP_SIGNING_SECRET, or none of them."
            )
        # The redirect URI and the events URL are both built from the public
        # origin, and Slack checks the redirect matches the one registered with
        # the app. Without the origin they would be built against nothing, so a
        # deployment configured to offer installs and unable to name itself is
        # a startup error rather than a broken button.
        if set_count and not self.messaging_public_url:
            raise ValueError(
                "A distributed Slack app is configured but MESSAGING_PUBLIC_URL "
                "is not. The install redirect and the events endpoint are built "
                "from it, and Slack rejects a redirect that does not match the "
                "one registered with the app."
            )
        return self

    @model_validator(mode="after")
    def _validate_discord_app(self) -> "SwitchConfig":
        required = (
            self.discord_app_client_id,
            self.discord_app_client_secret,
            self.discord_app_bot_token,
            self.discord_app_application_id,
        )
        set_count = sum(1 for value in required if value)
        if 0 < set_count < len(required):
            raise ValueError(
                "Partial distributed Discord app config: set all of "
                "DISCORD_APP_CLIENT_ID / DISCORD_APP_CLIENT_SECRET / "
                "DISCORD_APP_BOT_TOKEN / DISCORD_APP_APPLICATION_ID, or none "
                "of them."
            )
        # The OAuth redirect is built from the public origin, and Discord checks
        # it matches the one registered with the app byte for byte. Without the
        # origin a deployment offering the install button would build the
        # redirect against nothing, so it is a startup error rather than an
        # install that fails at Discord with nothing in our logs.
        if set_count and not self.messaging_public_url:
            raise ValueError(
                "A distributed Discord app is configured but MESSAGING_PUBLIC_URL "
                "is not. The install redirect is built from it, and Discord "
                "rejects a redirect that does not match the one registered with "
                "the app."
            )
        return self

    @model_validator(mode="after")
    def _validate_teams_app(self) -> "SwitchConfig":
        settings = {
            "TEAMS_APP_CLIENT_ID": self.teams_app_client_id,
            "TEAMS_APP_TENANT_ID": self.teams_app_tenant_id,
            "TEAMS_APP_CLIENT_SECRET": self.teams_app_client_secret,
            "TEAMS_APP_CERTIFICATE": self.teams_app_certificate,
            "TEAMS_APP_CERTIFICATE_PRIVATE_KEY": self.teams_app_certificate_private_key,
            "TEAMS_APP_FEDERATED_TOKEN_FILE": self.teams_app_federated_token_file,
            "TEAMS_APP_NOTIFICATION_CERTIFICATE": (
                self.teams_app_notification_certificate
            ),
            "TEAMS_APP_NOTIFICATION_PRIVATE_KEY": (
                self.teams_app_notification_private_key
            ),
            "TEAMS_APP_NOTIFICATION_PREVIOUS_PRIVATE_KEY": (
                self.teams_app_notification_previous_private_key
            ),
            "TEAMS_APP_PRIVACY_URL": self.teams_app_privacy_url,
            "TEAMS_APP_TERMS_URL": self.teams_app_terms_url,
            "TEAMS_APP_PARTNER_ID": self.teams_app_partner_id,
        }
        if not any(settings.values()):
            return self

        missing = [
            name
            for name in (
                "TEAMS_APP_CLIENT_ID",
                "TEAMS_APP_TENANT_ID",
                "TEAMS_APP_NOTIFICATION_CERTIFICATE",
                "TEAMS_APP_NOTIFICATION_PRIVATE_KEY",
                "TEAMS_APP_PRIVACY_URL",
                "TEAMS_APP_TERMS_URL",
            )
            if not settings[name]
        ]
        if missing:
            raise ValueError(
                "Partial distributed Teams app config: "
                f"{' / '.join(missing)} must be set as well. The app needs its "
                "id, the directory its bot is registered in, the keypair Graph "
                "encrypts captured messages to, and the privacy and terms pages "
                "its package names."
            )
        app_name = self.teams_app_name
        if (
            not app_name
            or app_name != app_name.strip()
            or len(app_name) > _TEAMS_APP_SHORT_NAME_LIMIT
        ):
            raise ValueError(
                f"TEAMS_APP_NAME must be 1 to {_TEAMS_APP_SHORT_NAME_LIMIT} "
                "characters with no spaces around it; Teams refuses an app "
                f"package whose short name is longer, got {app_name!r}."
            )
        partner_id = self.teams_app_partner_id
        if partner_id and not _TEAMS_APP_PARTNER_ID_RE.fullmatch(partner_id):
            raise ValueError(
                "TEAMS_APP_PARTNER_ID must be the publisher's Microsoft partner "
                "ID: digits only, at most 10 of them, as a Teams app package "
                f"takes it, got {partner_id!r}."
            )
        for name in ("TEAMS_APP_PRIVACY_URL", "TEAMS_APP_TERMS_URL"):
            parts = urlsplit(str(settings[name]))
            if parts.scheme != "https" or not parts.netloc:
                raise ValueError(
                    f"{name} must be an https URL; Teams refuses an app package "
                    f"naming anything else, got {settings[name]!r}."
                )

        try:
            uuid.UUID(str(self.teams_app_tenant_id))
        except ValueError as error:
            raise ValueError(
                "TEAMS_APP_TENANT_ID must be the id of the directory the bot is "
                "registered in (a GUID). A SingleTenant bot can only be issued "
                "tokens there, so `common` or `organizations` cannot work, got "
                f"{self.teams_app_tenant_id!r}."
            ) from error

        if bool(self.teams_app_certificate) != bool(
            self.teams_app_certificate_private_key
        ):
            raise ValueError(
                "TEAMS_APP_CERTIFICATE and TEAMS_APP_CERTIFICATE_PRIVATE_KEY must "
                "be set together: the certificate names the credential to "
                "Microsoft and the key signs with it."
            )
        kinds = [
            name
            for name, chosen in (
                ("TEAMS_APP_CLIENT_SECRET", self.teams_app_client_secret),
                ("TEAMS_APP_CERTIFICATE", self.teams_app_certificate),
                ("TEAMS_APP_FEDERATED_TOKEN_FILE", self.teams_app_federated_token_file),
            )
            if chosen
        ]
        if len(kinds) != 1:
            raise ValueError(
                "The distributed Teams app needs exactly one credential: "
                "TEAMS_APP_CLIENT_SECRET, TEAMS_APP_CERTIFICATE (with its private "
                "key), or TEAMS_APP_FEDERATED_TOKEN_FILE. "
                + (f"Got {', '.join(kinds)}." if kinds else "Got none.")
            )

        if self.teams_app_certificate:
            assert self.teams_app_certificate_private_key is not None
            _require_matching_keypair(
                "TEAMS_APP_CERTIFICATE",
                self.teams_app_certificate,
                "TEAMS_APP_CERTIFICATE_PRIVATE_KEY",
                self.teams_app_certificate_private_key,
            )
        assert self.teams_app_notification_certificate is not None
        assert self.teams_app_notification_private_key is not None
        _require_matching_keypair(
            "TEAMS_APP_NOTIFICATION_CERTIFICATE",
            self.teams_app_notification_certificate,
            "TEAMS_APP_NOTIFICATION_PRIVATE_KEY",
            self.teams_app_notification_private_key,
        )
        if self.teams_app_notification_previous_private_key:
            _require_rsa_private_key(
                "TEAMS_APP_NOTIFICATION_PREVIOUS_PRIVATE_KEY",
                self.teams_app_notification_previous_private_key,
            )
        if (
            self.teams_app_federated_token_file
            and not Path(self.teams_app_federated_token_file).is_file()
        ):
            raise ValueError(
                "TEAMS_APP_FEDERATED_TOKEN_FILE names "
                f"{self.teams_app_federated_token_file!r}, which is not a file. "
                "It is the projected service-account token the app presents to "
                "Microsoft in place of a secret, and is mounted before Switch "
                "starts."
            )

        # The bot's messaging endpoint and Graph's notification URL are both
        # built from the public origin, and Microsoft calls them from the
        # internet. Without it there is nothing to register with the bot.
        if not self.messaging_public_url:
            raise ValueError(
                "A distributed Teams app is configured but MESSAGING_PUBLIC_URL "
                "is not. The bot's messaging endpoint, the notification URL Graph "
                "delivers captured messages to, and the approval redirect are "
                "all built from it."
            )
        return self

    @model_validator(mode="after")
    def _validate_telegram_app(self) -> "SwitchConfig":
        required = (self.telegram_app_bot_token, self.telegram_app_webhook_secret)
        set_count = sum(1 for value in required if value)
        if 0 < set_count < len(required):
            raise ValueError(
                "Partial distributed Telegram app config: set both "
                "TELEGRAM_APP_BOT_TOKEN and TELEGRAM_APP_WEBHOOK_SECRET, or "
                "neither."
            )
        if not set_count:
            return self
        assert self.telegram_app_bot_token is not None
        assert self.telegram_app_webhook_secret is not None
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", self.telegram_app_bot_token):
            raise ValueError(
                "TELEGRAM_APP_BOT_TOKEN is not shaped like a Telegram bot token "
                "(<bot id>:<secret>, as BotFather issues it)."
            )
        # Telegram's own rule for `secret_token`. Checked here because
        # `setWebhook` would refuse it in a background task at boot, where the
        # failure reads as Telegram being unreachable rather than as this.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", self.telegram_app_webhook_secret):
            raise ValueError(
                "TELEGRAM_APP_WEBHOOK_SECRET must be at most 256 characters of "
                "A-Z, a-z, 0-9, _ and -, which is all Telegram accepts."
            )
        # Ours: the same floor as every other secret this deployment chooses,
        # since it is the whole of what proves an update came from Telegram.
        if len(self.telegram_app_webhook_secret) < 32:
            raise ValueError(
                "TELEGRAM_APP_WEBHOOK_SECRET must be at least 32 characters, got "
                f"{len(self.telegram_app_webhook_secret)}. `openssl rand -hex 32` "
                "makes one."
            )
        if not self.messaging_public_url:
            raise ValueError(
                "A distributed Telegram app is configured but "
                "MESSAGING_PUBLIC_URL is not. Telegram delivers every update "
                "to a webhook built from it."
            )
        port = urlsplit(self.messaging_public_url).port
        if port not in (None, 443, 80, 88, 8443):
            raise ValueError(
                "Telegram delivers webhooks only to ports 443, 80, 88 and 8443, "
                f"and MESSAGING_PUBLIC_URL names port {port}."
            )
        return self

    @property
    def gateway_oidc_enabled(self) -> bool:
        """The generic OIDC client is configured."""
        return bool(
            self.gateway_oidc_issuer_url
            and self.gateway_oidc_client_id
            and self.gateway_oidc_client_secret
        )

    @property
    def gateway_workos_sign_in(self) -> bool:
        return self.gateway_sign_in_provider == "workos"

    @property
    def gateway_sso_enabled(self) -> bool:
        """Some single sign-on is offered: the generic OIDC client, or WorkOS
        AuthKit. Both are reached through `/auth/oidc/login`."""
        return self.gateway_workos_sign_in or self.gateway_oidc_enabled

    @property
    def organizations_created_in_directory(self) -> bool:
        """Whether an organization created here is created in the WorkOS
        directory's account service first (`members_service.py`), so it
        exists in every product sharing the environment, with one workspace."""
        return self.organization_directory == "workos" and bool(
            self.members_service_url
        )

    @property
    def identity_issuer(self) -> str | None:
        """The issuer this server's single sign-on identities are kept and
        looked up under (`oidc_identities.iss`), or None with no single
        sign-on."""
        if self.gateway_workos_sign_in:
            return WORKOS_IDENTITY_ISSUER
        return self.gateway_oidc_issuer_url if self.gateway_oidc_enabled else None

    @property
    def gateway_signup_open(self) -> bool:
        # Sign-up does not verify email ownership and an OIDC login links to an
        # existing user by email, so a signed-up account could pre-claim one.
        return (
            self.gateway_signup_enabled
            and self.gateway_password_login_enabled
            and not self.gateway_sso_enabled
            and self.gateway_signup_mode in ("default_tenant", "open")
        )

    @property
    def gateway_signup_joins_tenant_zero(self) -> bool:
        # Console signs people up only where the new account has a workspace:
        # it has no step for creating one.
        return self.gateway_signup_open and self.gateway_signup_mode == "default_tenant"

    @property
    def gateway_oidc_metadata_url(self) -> str:
        if self.gateway_oidc_issuer_url is None:
            raise ValueError("gateway_oidc_issuer_url is not set")
        return (
            f"{self.gateway_oidc_issuer_url.rstrip('/')}"
            "/.well-known/openid-configuration"
        )

    @property
    def database_url(self) -> str:
        """The runtime connection: the restricted role that serves every request."""
        return (
            f"postgresql+asyncpg://{self.db_user}:{self.db_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    @property
    def owner_database_url(self) -> str | None:
        """The schema owner's connection, or None if this deployment has none.

        Same host, port and database as the runtime connection — only the role
        differs. Two roles rather than two databases is the entire shape: the
        owner exists so that something can run DDL, and the runtime role exists
        so that nothing serving a request can.
        """
        if self.db_owner_user is None or self.db_owner_password is None:
            return None
        return (
            f"postgresql+asyncpg://{self.db_owner_user}:{self.db_owner_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    @property
    def db_connect_args(self) -> dict[str, object]:
        """asyncpg connect args derived from config.

        TLS is passed as asyncpg's ``ssl`` string argument (it accepts the same
        modes as libpq's ``sslmode``). ``disable`` means no argument at all, so
        plain connections behave exactly as before.

        With a CA bundle configured, an :class:`ssl.SSLContext` is passed
        instead, because the string form gives asyncpg no way to be told which
        authorities to trust.
        """
        if self.db_ssl_mode == "disable":
            return {}
        if self.db_ssl_root_cert is None:
            return {"ssl": self.db_ssl_mode}
        context = ssl.create_default_context(cafile=self.db_ssl_root_cert)
        context.verify_mode = ssl.CERT_REQUIRED
        # verify-ca proves the certificate chains to a trusted CA; verify-full
        # additionally proves it was issued for the host we asked for.
        context.check_hostname = self.db_ssl_mode == "verify-full"
        return {"ssl": context}


def deprecated_env_names() -> list[str]:
    """Settings read from a name kept only for compatibility, as warnings.

    Checked against the environment rather than the parsed config, which
    cannot tell which of a field's names supplied it.
    """
    warnings = []
    if "MATRIX_SERVER_NAME" in os.environ and "ID_SERVER_NAME" not in os.environ:
        warnings.append(
            "MATRIX_SERVER_NAME is deprecated and will stop being read in a later "
            "release; set ID_SERVER_NAME instead."
        )
    if "REQUEST_BODY_MAX_BYTES" in os.environ:
        if "REQUEST_MAX_BYTES" in os.environ:
            warnings.append(
                "REQUEST_BODY_MAX_BYTES is deprecated and ignored while "
                "REQUEST_MAX_BYTES is set; remove it."
            )
        else:
            warnings.append(
                "REQUEST_BODY_MAX_BYTES is deprecated and will stop being read in "
                "a later release; set REQUEST_MAX_BYTES instead."
            )
    if "ATTACHMENT_UPLOAD_MAX_BYTES" in os.environ:
        warnings.append(
            "ATTACHMENT_UPLOAD_MAX_BYTES is no longer read: an upload's body is "
            "held to MEDIA_MAX_BYTES_PER_POST, or AGENT_MEDIA_MAX_FILES files of "
            "AGENT_MEDIA_MAX_BYTES if that is less; remove it."
        )
    if "DECISION_AUTO_ROUTE_DEFAULT_ON" in os.environ:
        if "DECISION_DEFAULT_ROUTING" in os.environ:
            warnings.append(
                "DECISION_AUTO_ROUTE_DEFAULT_ON is deprecated and ignored while "
                "DECISION_DEFAULT_ROUTING is set; remove it."
            )
        else:
            warnings.append(
                "DECISION_AUTO_ROUTE_DEFAULT_ON is deprecated and will stop being "
                "read in a later release; set DECISION_DEFAULT_ROUTING to "
                "auto_route, follow_ups or mentions_only instead (false reads as "
                "follow_ups)."
            )
    return warnings
