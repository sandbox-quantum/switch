"""Creating Switch's GitHub App from a manifest, so nobody fills in GitHub's
form or copies its keys by hand.

The page posts `github_app_manifest`'s manifest to GitHub's new-App form
(`manifest_form_action`) with a `state` of its own. Whoever creates the App
there is sent to the manifest's `redirect_url` with a one-time code and that
state; the page checks the state, and Switch trades the code for the App's
client ID, client secret and private key (`convert_manifest_code`), within
the hour GitHub allows. The saved App is then checked like one entered by
hand. https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from switch_core.connections.app_checks import VendorUnreachableError

GITHUB_CONVERSIONS_URL = "https://api.github.com/app-manifests/{code}/conversions"

# GitHub's limit on an App's name; the person can change it on GitHub's form.
NAME_LIMIT = 34

# What GitHub shows on the App's page and when someone installs it.
DESCRIPTION = (
    "Lets AI agents in Switch clone, branch, push, open pull requests and "
    "work on issues in the repositories you choose, acting as this App."
)

GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


class ManifestCodeRefusedError(ValueError):
    """GitHub would not trade the code: it was used, or is over an hour old."""


@dataclass(frozen=True)
class CreatedApp:
    """What GitHub hands back for an App made from a manifest. `pem` and
    `client_secret` are secrets: neither is logged or returned."""

    client_id: str
    client_secret: str = field(repr=False)
    pem: str = field(repr=False)
    name: str
    owner: str
    html_url: str


@dataclass(frozen=True)
class ManifestOrganization:
    """The Switch organization an App is made for: its id and its name."""

    id: str
    name: str


def _fit(name: str, limit: int) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


def app_name(
    public_url: str, organization: ManifestOrganization | None, tag: str
) -> str:
    """The name GitHub's form starts from. GitHub keeps App names unique
    across all of GitHub, and an App deleted there keeps its name for a while,
    so an organization's App is named for it with `tag`, random and new each
    time one is made: "Switch for Acme (1a2b3c)". Two organizations of one
    name, or one making its App again, don't ask for a name already taken.
    The server's own App is named for the server, "Switch
    (switch.example.com)", so two servers' Apps can be told apart."""
    if organization is None:
        host = urlsplit(public_url).netloc or public_url
        return _fit(f"Switch ({host})", NAME_LIMIT)
    suffix = f" ({tag})"
    prefix = "Switch for "
    org = _fit(organization.name.strip(), NAME_LIMIT - len(prefix) - len(suffix))
    return f"{prefix}{org}{suffix}"


def github_app_manifest(
    public_url: str,
    callback_url: str,
    redirect_url: str,
    only_owner: bool,
    organization: ManifestOrganization | None,
    name_tag: str,
) -> dict[str, Any]:
    """Every setting the hand-made App needs: called back at Switch, Contents,
    Pull requests and Issues read and write, installable by any account or, with
    `only_owner`, only by the account that owns it (a private App), and no
    webhook, which Switch doesn't use. `hook_attributes` is left out rather
    than sent inactive: GitHub checks its URL either way, and refuses one it
    can't reach, such as a server on localhost."""
    return {
        "name": app_name(public_url, organization, name_tag),
        "url": public_url,
        "description": DESCRIPTION,
        "redirect_url": redirect_url,
        "callback_urls": [callback_url],
        "public": not only_owner,
        "default_permissions": {
            "contents": "write",
            "pull_requests": "write",
            "issues": "write",
        },
        "default_events": [],
        "request_oauth_on_install": False,
    }


def manifest_form_action(organization: str | None) -> str:
    """GitHub's new-App form, on the person's own account or an organization
    they own."""
    if organization is None:
        return "https://github.com/settings/apps/new"
    if not GITHUB_LOGIN.match(organization):
        raise ValueError(f"{organization!r} is not a GitHub organization name.")
    return f"https://github.com/organizations/{organization}/settings/apps/new"


async def convert_manifest_code(http: httpx.AsyncClient, code: str) -> CreatedApp:
    """The App GitHub made for `code`. Raises `ManifestCodeRefusedError` when
    GitHub refuses the code, `VendorUnreachableError` when it can't be asked."""
    try:
        response = await http.post(
            GITHUB_CONVERSIONS_URL.format(code=code),
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=20.0,
        )
    except httpx.HTTPError as error:
        raise VendorUnreachableError(f"Couldn't reach GitHub: {error}") from None
    if response.status_code in (404, 422):
        raise ManifestCodeRefusedError(
            "GitHub didn't accept the code it sent back. It works once, for an "
            "hour: create the App again."
        )
    if response.status_code >= 400:
        raise VendorUnreachableError(
            f"GitHub answered {response.status_code} when Switch asked for the App."
        )
    try:
        body = response.json()
        return CreatedApp(
            client_id=str(body["client_id"]),
            client_secret=str(body["client_secret"]),
            pem=str(body["pem"]),
            name=str(body["name"]),
            owner=str(body["owner"]["login"]),
            html_url=str(body["html_url"]),
        )
    except (ValueError, KeyError, TypeError):
        raise VendorUnreachableError(
            "GitHub made the App but its answer wasn't what Switch expected, so "
            "nothing was saved. Delete the new App in GitHub's Developer "
            "settings and create it again."
        ) from None


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def redirect_allowed(public_url: str, redirect_url: str) -> bool:
    """Whether GitHub may send the one-time code to `redirect_url`: a page of
    this Switch server, or a listener on the person's own computer (Switch
    Console's). Whoever holds the code can take the App's private key."""
    target = urlsplit(redirect_url)
    if target.scheme == "http" and target.hostname in LOOPBACK_HOSTS:
        return True
    public = urlsplit(public_url)
    return (target.scheme, target.netloc) == (public.scheme, public.netloc)
