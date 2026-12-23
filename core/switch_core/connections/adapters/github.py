"""GitHub, as the credential broker reaches it: a GitHub App.

A person connects their GitHub account through the App (the user-to-server
sign-in Core refreshes); a grant names one of the App's installations and some
of its repositories. A token is an installation token for exactly those
repositories, with the level's permissions from the catalog, and acts as the
App. Before every grant and every issue the person's own sign-in is asked
which of those repositories they still see, and for write, can push to, so a
grant never reaches further than its owner does.

A person may instead paste a personal access token of their own (the
entry's `auth.paste` method `token`). It reaches whatever they let it, acts
as them, and only GitHub can revoke it, so a grant on it is on or off and
names no repositories, and the token is handed out as it is. Before every
grant and every issue GitHub is asked whose it is (`GET /user`), and a token
GitHub names no expiration date for is reported as one that never ends.

An App whose permissions stop short of what the catalog's write level asks
for, as GitHub answered when it was saved or last checked
(`connections/app_checks.py`), lets agents read only: the broker refuses a
write grant on it, and a token for one made before.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from switch_core.config import SwitchConfig
from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    GrantResourceGroup,
    GrantResourceItem,
    GrantResources,
    Identity,
    IssuedToken,
    IssueRequest,
    Pasted,
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.adapters.api_key import checked_fields
from switch_core.connections.adapters.github_placement import (
    Placement,
    chosen_repositories,
    initial_chosen,
    missing_repositories,
    place,
)
from switch_core.connections.loader import (
    AccessLevel,
    ConnectionDefinition,
    PasteExpiry,
    PasteMethod,
    render,
)
from switch_core.providers.github import (
    GitHubAuthorizationError,
    GitHubConnections,
    GitHubError,
    GitHubLocated,
    GitHubUnavailableError,
    repository_writable,
    token_owner,
)
from switch_core.providers.github_installation import (
    MAX_REPOSITORIES,
    AppPermissions,
    GitHubInstallationCredentials,
    InstallationPermissions,
)

logger = logging.getLogger(__name__)

# A GitHub App permission's levels as `GET /app` names them, least first.
PERMISSION_LEVELS = ("read", "write", "admin")


def level_permissions(
    definition: ConnectionDefinition, access: AccessLevel
) -> dict[str, AccessLevel]:
    """The App permissions the catalog's `access` level asks for; none for a
    level the entry does not have."""
    levels = definition.access
    if levels is None:
        raise ValueError(f"{definition.name} lists no access levels.")
    level = getattr(levels, access)
    return {} if level is None else dict(level.permissions or {})


def level_optional_permissions(
    definition: ConnectionDefinition, access: AccessLevel
) -> dict[str, AccessLevel]:
    """The App permissions the catalog's `access` level asks for only where
    an installation has accepted them; none for a level the entry does not
    have."""
    levels = definition.access
    if levels is None:
        raise ValueError(f"{definition.name} lists no access levels.")
    level = getattr(levels, access)
    return {} if level is None else dict(level.optional_permissions or {})


def permission_rank(level: object) -> int:
    """Where `level` stands among GitHub's, -1 for none or one unknown."""
    return PERMISSION_LEVELS.index(level) if level in PERMISSION_LEVELS else -1


def permissions_short(
    wanted: Mapping[str, AccessLevel], held: Mapping[str, object]
) -> list[str]:
    """The permissions `wanted` asks for that `held`, an App's permissions as
    `GET /app` answers them, has at a lower level or not at all."""
    return [
        name
        for name, level in wanted.items()
        if permission_rank(held.get(name)) < permission_rank(level)
    ]


# An optional permission given at a rank from `permission_rank`, -1 first.
_GIVEN_AT_RANK: tuple[AccessLevel | None, ...] = (None, "read", "write")

# How long what an installation accepted, and what the App asks for, are
# kept before GitHub is asked again: a permission an owner accepts reaches new
# tokens within this. A refusal re-reads an installation at most this often.
INSTALLATION_PERMISSIONS_TTL_SECONDS = 300.0


def token_permissions(
    required: Mapping[str, AccessLevel],
    optional: Mapping[str, AccessLevel],
    accepted: Mapping[str, object],
) -> tuple[dict[str, AccessLevel], dict[str, AccessLevel | None]]:
    """What to ask a token for, and the optional permissions it gets less of
    than the level asks for.

    Every required permission as the level names it. Each optional one at
    the lower of the level's and what the installation accepted (`accepted`,
    as `GET /app/installations/{id}` answers), and left out where it
    accepted none. The second answer names each optional permission given
    less than the level's, with what it was given (None for left out)."""
    permissions: dict[str, AccessLevel] = dict(required)
    short: dict[str, AccessLevel | None] = {}
    for name, wanted in optional.items():
        # At most the level's, which is read or write.
        rank = min(permission_rank(wanted), permission_rank(accepted.get(name)))
        given = _GIVEN_AT_RANK[rank + 1]
        if given is not None:
            permissions[name] = given
        if given != wanted:
            short[name] = given
    return permissions, short


def _withheld(
    name: str,
    level: AccessLevel,
    given: AccessLevel | None,
    installation: InstallationPermissions,
    asked: AppPermissions | None,
) -> dict[str, Any]:
    """An optional permission a token got less of than its level, and who
    can change that: the App's owner, in its settings, while the App asks for
    less; otherwise an owner of the installation's account, who accepts it.
    Neither is named when what the App asks for could not be read."""
    if asked is None:
        return {
            "permission": name,
            "level": level,
            "given": given,
            "missing_from": None,
            "account": None,
            "url": None,
        }
    if permission_rank(asked.permissions.get(name)) < permission_rank(level):
        return {
            "permission": name,
            "level": level,
            "given": given,
            "missing_from": "app",
            "account": asked.owner,
            "url": asked.settings_url,
        }
    return {
        "permission": name,
        "level": level,
        "given": given,
        "missing_from": "installation",
        "account": installation.account,
        "url": installation.html_url,
    }


def permission_name(name: str) -> str:
    """A permission as the App's settings page names it: `Pull requests`."""
    return name.replace("_", " ").capitalize()


@dataclass(frozen=True)
class GitHubApp:
    """The App this deployment is set up with.

    `signer` is None only on the deprecated `HOSTED_GITHUB_CONFIG_PATH`, which
    names no signing key: GitHub can then be connected, but nothing granted.
    `lacks_write` names the permissions the catalog's write level asks for
    that GitHub said the App lacks, when it was saved or last checked: while
    it names any, agents can only read through the App. An App Switch has
    not asked about (one from configuration, or copied in from it and not
    checked since) is taken to lack none.
    """

    connections: GitHubConnections
    signer: GitHubInstallationCredentials | None
    lacks_write: tuple[str, ...]

    @property
    def read_only(self) -> bool:
        return bool(self.lacks_write)


def load_github_app(config: SwitchConfig) -> GitHubApp | None:
    """The App from `GITHUB_APP_*`, or from the deprecated hosted settings."""
    if config.github_app_config_path is not None:
        if config.github_app_private_key_path is None:
            raise ValueError("GITHUB_APP_PRIVATE_KEY_PATH is not set.")
        connections = GitHubConnections.from_file(config.github_app_config_path)
        return GitHubApp(
            connections,
            GitHubInstallationCredentials.from_file(
                connections.client_id, config.github_app_private_key_path
            ),
            lacks_write=(),
        )
    if config.hosted_github_config_path is None:
        return None
    logger.warning(
        "The GitHub App is configured through HOSTED_GITHUB_CONFIG_PATH, which "
        "is deprecated and will be removed, and no signing key is configured, so "
        "GitHub can be connected but not granted to agents. Set "
        "GITHUB_APP_CONFIG_PATH and GITHUB_APP_PRIVATE_KEY_PATH instead."
    )
    return GitHubApp(
        GitHubConnections.from_file(config.hosted_github_config_path),
        None,
        lacks_write=(),
    )


def _reach(resources: dict[str, Any]) -> tuple[int, list[int]]:
    installation_id = resources.get("installation_id")
    repository_ids = resources.get("repository_ids")
    if (
        type(installation_id) is not int
        or installation_id <= 0
        or not isinstance(repository_ids, list)
        or not 1 <= len(repository_ids) <= MAX_REPOSITORIES
        or any(type(i) is not int or i <= 0 for i in repository_ids)
        or len(set(repository_ids)) != len(repository_ids)
    ):
        raise ServiceAdapterError(
            "Choose one GitHub installation and 1 to "
            f"{MAX_REPOSITORIES} of its repositories."
        )
    return installation_id, sorted(repository_ids)


# How long a grant with repositories missing goes before a token request
# looks for them again.
RECHECK_MISSING_AFTER = timedelta(minutes=2)


class PlacementStale(ServiceAdapterError):
    """The grant's placement no longer holds: the owner no longer reaches
    its installation or one of its repositories, or can't push to one. The
    broker places it again, rather than refusing at once."""


def _vendor_error(error: GitHubError) -> ServiceAdapterError:
    if isinstance(error, GitHubAuthorizationError):
        return ReauthorizationRequiredError(str(error))
    if isinstance(error, GitHubUnavailableError):
        return ServiceUnavailableError(str(error))
    return ServiceAdapterError(str(error))


def _pasted_error(error: GitHubError) -> ServiceAdapterError:
    if isinstance(error, GitHubAuthorizationError):
        return ReauthorizationRequiredError(
            "GitHub refused the pasted token, which may be wrong, revoked or expired."
        )
    return _vendor_error(error)


class GitHubAdapter:
    def __init__(
        self,
        definition: ConnectionDefinition,
        connections: GitHubConnections | None,
        signer: GitHubInstallationCredentials | None,
        *,
        read_only: bool,
    ) -> None:
        """`connections` is the App people sign in through; None where no App
        is set up, so GitHub is connected only with a pasted token."""
        if definition.adapter != "github":
            raise ValueError(f"{definition.slug} is not a github entry.")
        if connections is None and not definition.auth.paste:
            raise ValueError("GitHub without its App needs a way to paste a token.")
        self._paste = definition.auth.paste
        self._connections = connections
        self._signer = signer
        self.app_set_up = connections is not None
        # Without the App only a pasted token is issued, which needs no
        # signing key; with it, an App token does.
        self.can_issue = signer is not None or connections is None
        self.read_only = read_only
        # Each installation's accepted permissions, and when they were read
        # (`time.monotonic`).
        self._accepted: dict[int, tuple[float, InstallationPermissions]] = {}
        # When a refusal last had an installation read again.
        self._reread_at: dict[int, float] = {}
        # What the App asks for, and when it was read.
        self._asked: tuple[float, AppPermissions] | None = None

    def _app(self) -> GitHubConnections:
        """The App, for what only a sign-in through it does."""
        if self._connections is None:
            raise ServiceAdapterError(
                "The Switch GitHub App isn't set up on this server, so only a "
                "pasted personal access token connects GitHub here."
            )
        return self._connections

    def current_client_id(self, choices: Mapping[str, str]) -> str | None:
        return None if self._connections is None else self._connections.client_id

    @property
    def app_slug(self) -> str | None:
        """The App's name as its GitHub URL has it, or None with no App."""
        return None if self._connections is None else self._connections.slug

    # ── A personal access token pasted in place of the sign-in ───────────────

    def paste_method(self, name: str) -> PasteMethod:
        method = next((m for m in self._paste if m.name == name), None)
        if method is None:
            raise ServiceAdapterError(f"GitHub takes no pasted {name}.")
        return method

    def checked_paste(
        self, method: PasteMethod, submitted: Mapping[str, str]
    ) -> dict[str, str]:
        """The pasted token, one printable line, and nothing else."""
        return checked_fields("GitHub", method.fields, submitted, {})

    def pasted_secret(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> ConnectionSecret:
        """What a connection made with a pasted token stores: the token
        itself, which is what git and gh are handed."""
        if choices:
            raise ServiceAdapterError("GitHub takes no choices with a pasted token.")
        return ConnectionSecret(
            {"access_token": values[method.fields[0].name], "method": method.name}
        )

    def pasted(self, secret: ConnectionSecret) -> Pasted | None:
        name = secret.values.get("method")
        if name is None:
            return None
        method = (
            next((m for m in self._paste if m.name == name), None)
            if isinstance(name, str)
            else None
        )
        if method is None:
            raise ReauthorizationRequiredError(
                "The GitHub connector was made with a credential Switch no longer "
                "takes."
            )
        token = secret.access_token
        if token is None:
            raise ReauthorizationRequiredError(
                "The GitHub connector holds no pasted token."
            )
        return Pasted(method, {method.fields[0].name: token}, {})

    def _paste_headers(
        self, method: PasteMethod, values: Mapping[str, str]
    ) -> dict[str, str]:
        return {name: render(value, values) for name, value in method.headers.items()}

    async def check_pasted(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> PasteExpiry:
        """Whether GitHub takes the token, and whether it names an expiration
        date for it: `never` for a token made without one."""
        try:
            owner = await token_owner(self._paste_headers(method, values))
        except GitHubError as error:
            raise _pasted_error(error) from None
        return "vendor" if owner.expires else "never"

    async def identify_pasted(
        self, method: PasteMethod, values: Mapping[str, str], choices: Mapping[str, str]
    ) -> Identity:
        """The GitHub account the token acts as: its id, and its login."""
        try:
            owner = await token_owner(self._paste_headers(method, values))
        except GitHubError as error:
            raise _pasted_error(error) from None
        return Identity(str(owner.user_id), owner.login)

    # ── ServiceAdapter ───────────────────────────────────────────────────────

    async def refresh(self, secret: ConnectionSecret) -> ConnectionSecret:
        if secret.values.get("method") is not None:
            # The broker checks a pasted token instead, and never asks.
            raise ServiceAdapterError("A token pasted for GitHub is not refreshed.")
        refresh_token = secret.values.get("refresh_token")
        refresh_expires_at = secret.values.get("refresh_expires_at")
        if (
            not isinstance(refresh_token, str)
            or not refresh_token
            or not isinstance(refresh_expires_at, int | float)
            or refresh_expires_at <= time.time()
        ):
            raise ReauthorizationRequiredError("The GitHub sign-in has expired.")
        try:
            refreshed = await self._app().exchange(
                {"grant_type": "refresh_token", "refresh_token": refresh_token}
            )
        except GitHubError as error:
            raise _vendor_error(error) from None
        return ConnectionSecret({**secret.values, **refreshed})

    async def list_grant_resources(
        self, access_token: str, *, pasted: bool
    ) -> GrantResources | None:
        """Installations and repositories the owner can choose from, or None
        for a pasted GitHub token (which grants whatever the token allows)."""
        if pasted:
            return None
        try:
            reach = await self._app().repositories(access_token)
        except GitHubError as error:
            raise _vendor_error(error) from None
        groups = tuple(
            GrantResourceGroup(
                id=str(installation["id"]),
                label=str(installation["account"]),
                items=tuple(
                    GrantResourceItem(
                        id=str(repo["name"]),
                        label=str(repo["name"]),
                        writable=repository_writable(repo),
                    )
                    for repo in installation["repositories"]
                ),
            )
            for installation in reach.installations
        )
        hint = (
            'Pass resources={"repositories": ["owner/name", ...]} to '
            "set_agent_service (repositories in one grant must belong to "
            "one GitHub account)."
        )
        if reach.sso_hidden:
            hint += (
                " Some organizations hide repositories until you authorize "
                "SSO for the GitHub App."
            )
        return GrantResources(
            resource_kind="repositories",
            resource_key="repositories",
            groups=groups,
            hint=hint,
        )

    async def resolve_grant_resources(
        self, access_token: str, resources: dict[str, Any], *, pasted: bool
    ) -> dict[str, Any]:
        """Translate `{"repositories": ["owner/name", ...]}` into the
        installation and repository IDs `check_grant` expects; pass already-
        normalized dicts through unchanged."""
        if pasted or "repositories" not in resources:
            return resources
        extra = set(resources) - {"repositories"}
        if extra:
            raise ServiceAdapterError(
                'Pass only {"repositories": ["owner/name", ...]} when naming '
                "GitHub repositories."
            )
        raw = resources["repositories"]
        if (
            not isinstance(raw, list)
            or not raw
            or len(raw) > MAX_REPOSITORIES
            or not all(isinstance(name, str) and name.strip() for name in raw)
        ):
            raise ServiceAdapterError(
                f"Choose 1 to {MAX_REPOSITORIES} GitHub repositories as "
                '"owner/name" strings.'
            )
        return await self.resolve_repositories(
            access_token, [name.strip() for name in raw]
        )

    async def resolve_repositories(
        self, access_token: str, names: list[str]
    ) -> dict[str, Any]:
        """A grant's resources for repositories named `owner/name`: the one
        installation of the App that reaches them all, and their ids."""
        try:
            reach = await self._app().repositories(access_token)
        except GitHubError as error:
            raise _vendor_error(error) from None
        wanted = {name.lower(): name for name in names}
        for installation in reach.installations:
            found = {
                repo["name"].lower(): repo["id"]
                for repo in installation["repositories"]
                if repo["name"].lower() in wanted
            }
            if len(found) == len(wanted):
                return {
                    "installation_id": installation["id"],
                    "repository_ids": sorted(found.values()),
                }
        reached = {
            repo["name"].lower()
            for installation in reach.installations
            for repo in installation["repositories"]
        }
        unseen = sorted(name for key, name in wanted.items() if key not in reached)
        if unseen:
            raise ServiceAdapterError(
                "Your GitHub account does not reach "
                f"{', '.join(unseen)} through the GitHub App. Install the App on "
                "it, or check the name is owner/name."
            )
        raise ServiceAdapterError(
            "One GitHub grant reaches repositories of one installation of the "
            f"GitHub App, and {', '.join(names)} span several."
        )

    async def check_grant(
        self, access_token: str, request: IssueRequest
    ) -> dict[str, Any]:
        resources, _ = await self.check_grant_placement(access_token, request)
        return resources

    async def check_grant_placement(
        self, access_token: str, request: IssueRequest
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """`check_grant`, and what the grant chose (`chosen_resources`): the
        repositories just checked, every one reached."""
        if request.pasted:
            if request.resources:
                raise PlacementStale(
                    "A grant on a pasted GitHub token reaches what the token does; "
                    "it names no repositories. Grant GitHub to the agent again, "
                    "or sign in through the GitHub App again."
                )
            return {}, {}
        if request.resources.get("installation_id") is None and isinstance(
            request.resources.get("repository_ids"), list
        ):
            raise PlacementStale(
                "The GitHub App in use reaches none of this grant's repositories."
            )
        installation_id, repository_ids = _reach(request.resources)
        try:
            reached = await self._app().installation_repositories(
                access_token, installation_id, set(repository_ids)
            )
        except GitHubError as error:
            raise _vendor_error(error) from None
        if reached is None:
            raise PlacementStale(
                "Your GitHub account no longer reaches the chosen installation of "
                "the GitHub App."
            )
        visible = {repo["id"]: repo for repo in reached}
        unseen = [i for i in repository_ids if i not in visible]
        if unseen:
            raise PlacementStale(
                "Your GitHub account no longer has access to "
                f"{len(unseen)} of the chosen repositories."
            )
        if request.access == "write":
            read_only = sorted(
                visible[i]["name"]
                for i in repository_ids
                if not repository_writable(visible[i])
            )
            if read_only:
                raise PlacementStale(
                    "Your GitHub account cannot push to "
                    f"{', '.join(read_only)}, so it cannot be granted for writing."
                )
        return {
            "installation_id": installation_id,
            "repository_ids": repository_ids,
            # By name, for the agent and its owner to read; never checked.
            "repository_names": sorted(visible[i]["name"] for i in repository_ids),
        }, initial_chosen([visible[i] for i in repository_ids])

    async def locate(self, access_token: str, wanted: set[int]) -> GitHubLocated:
        """Where the owner reaches `wanted` through this App now."""
        try:
            return await self._app().locate(access_token, wanted)
        except GitHubError as error:
            raise _vendor_error(error) from None

    def placement(
        self,
        resources: dict[str, Any],
        chosen: dict[str, Any],
        access: AccessLevel,
        located: GitHubLocated,
    ) -> Placement:
        """A grant placed again on what `locate` found."""
        previous = resources.get("installation_id")
        return place(
            chosen_repositories(resources, chosen),
            previous_installation=previous if type(previous) is int else None,
            write=access == "write",
            located=located,
            app_slug=self.app_slug,
        )

    @staticmethod
    def wanted(resources: dict[str, Any], chosen: dict[str, Any]) -> set[int]:
        return {repo["id"] for repo in chosen_repositories(resources, chosen)}

    @staticmethod
    def due_for_check(
        chosen: dict[str, Any], checked_at: datetime | None, now: datetime
    ) -> bool:
        """Whether a grant with repositories missing was last checked long
        enough ago to look again before a token is issued, so one added back
        on GitHub comes back without anyone asking."""
        return bool(missing_repositories(chosen)) and (
            checked_at is None or now - checked_at > RECHECK_MISSING_AFTER
        )

    async def issue(self, access: AccessToken, request: IssueRequest) -> IssuedToken:
        resources = await self.check_grant(access.token, request)
        if request.pasted:
            # The owner's own token, which only GitHub can revoke: the broker
            # checked it with GitHub under the connection's lock.
            return IssuedToken(
                token=access.token,
                expires_at=access.expires_at,
                resources=resources,
                revocable=False,
                reach=request.reach,
                withheld=[],
            )
        required = request.reach.get("permissions")
        optional = request.reach.get("optional_permissions", {})
        if not isinstance(required, dict) or not isinstance(optional, dict):
            raise ServiceAdapterError("GitHub grants name App permissions.")
        signer = self._signer
        if signer is None:
            raise ServiceAdapterError(
                "GitHub cannot be granted here: no signing key is configured."
            )
        installation_id = resources["installation_id"]
        try:
            if not optional:
                token = await signer.mint(
                    installation_id, resources["repository_ids"], required
                )
                return IssuedToken(
                    token=token.token,
                    expires_at=token.expires_at,
                    resources=resources,
                    revocable=True,
                    reach={"permissions": dict(required)},
                    withheld=[],
                )
            installation, fresh = await self._installation(signer, installation_id)
            permissions, short = token_permissions(
                required, optional, installation.permissions
            )
            try:
                token = await signer.mint(
                    installation_id, resources["repository_ids"], permissions
                )
            except GitHubUnavailableError:
                raise
            except GitHubError:
                # What was kept may be out of date (the App lost a permission
                # since): read it again, at most once a while per
                # installation, and ask for what that allows if it differs.
                now = time.monotonic()
                reread = self._reread_at.get(installation_id)
                if (
                    fresh
                    or permissions == required
                    or (
                        reread is not None
                        and now - reread < INSTALLATION_PERMISSIONS_TTL_SECONDS
                    )
                ):
                    raise
                self._prune_caches(now)
                self._reread_at[installation_id] = now
                self._accepted.pop(installation_id, None)
                installation, _ = await self._installation(signer, installation_id)
                again, short = token_permissions(
                    required, optional, installation.permissions
                )
                if again == permissions:
                    raise
                self._asked = None
                permissions = again
                token = await signer.mint(
                    installation_id, resources["repository_ids"], permissions
                )
            asked: AppPermissions | None = None
            if short:
                try:
                    asked = await self._app_permissions(signer)
                except GitHubError as error:
                    logger.warning(
                        "Could not read the GitHub App's permissions to say why "
                        "installation %s's token lacks %s: %s",
                        installation_id,
                        ", ".join(sorted(short)),
                        error,
                    )
        except GitHubError as error:
            raise _vendor_error(error) from None
        return IssuedToken(
            token=token.token,
            expires_at=token.expires_at,
            resources=resources,
            revocable=True,
            reach={"permissions": permissions},
            withheld=[
                _withheld(name, optional[name], given, installation, asked)
                for name, given in sorted(short.items())
            ],
        )

    def _prune_caches(self, now: float) -> None:
        cutoff = now - INSTALLATION_PERMISSIONS_TTL_SECONDS
        for key in [k for k, (at, _) in self._accepted.items() if at <= cutoff]:
            del self._accepted[key]
        for key in [k for k, at in self._reread_at.items() if at <= cutoff]:
            del self._reread_at[key]

    async def _installation(
        self, signer: GitHubInstallationCredentials, installation_id: int
    ) -> tuple[InstallationPermissions, bool]:
        """What `installation_id` has accepted, and whether it was read from
        GitHub just now rather than kept."""
        kept = self._accepted.get(installation_id)
        now = time.monotonic()
        if kept is not None and now - kept[0] < INSTALLATION_PERMISSIONS_TTL_SECONDS:
            return kept[1], False
        self._prune_caches(now)
        installation = await signer.installation(installation_id)
        self._accepted[installation_id] = (now, installation)
        return installation, True

    async def _app_permissions(
        self, signer: GitHubInstallationCredentials
    ) -> AppPermissions:
        """What the App asks installations for, kept a while."""
        now = time.monotonic()
        if (
            self._asked is not None
            and now - self._asked[0] < INSTALLATION_PERMISSIONS_TTL_SECONDS
        ):
            return self._asked[1]
        asked = await signer.app()
        self._asked = (now, asked)
        return asked

    async def revoke_issued(self, token: str) -> None:
        try:
            await GitHubInstallationCredentials.revoke(token)
        except GitHubError as error:
            raise _vendor_error(error) from None

    async def revoke_connection(self, secret: ConnectionSecret, method: str) -> bool:
        if method != "oauth":
            raise ConnectionNotRevocable(
                "Switch has forgotten the pasted GitHub token but cannot revoke "
                "it. Delete it in GitHub to stop it working: "
                "https://github.com/settings/personal-access-tokens"
            )
        token = secret.access_token
        if token is None:
            return False
        try:
            await self._app().revoke(token)
        except GitHubError as error:
            raise _vendor_error(error) from None
        return True

    def summary(
        self, agent_name: str, access: AccessLevel, resources: dict[str, Any]
    ) -> str:
        if not resources:
            return (
                f"{agent_name} can use GitHub with your personal access token, "
                "as far as it allows, acting as you."
            )
        verb = "read and push to" if access == "write" else "read"
        names = resources.get("repository_names")
        if isinstance(names, list) and names:
            return (
                f"{agent_name} can {verb} {', '.join(names)}, acting as the GitHub App."
            )
        count = len(resources.get("repository_ids", []))
        noun = "repository" if count == 1 else "repositories"
        return f"{agent_name} can {verb} {count} {noun}, acting as the GitHub App."
