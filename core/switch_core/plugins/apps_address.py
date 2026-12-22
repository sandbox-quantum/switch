"""The apps address (`PLUGIN_APPS_URL`): where Switch serves, to browsers,
the screens of plug-ins it hosts and the items of plug-ins whose store it
keeps.

It is a host of its own, never the dashboard's. What is served there is code
a workspace uploaded or an agent wrote, and what a page can reach in a
browser goes by its host: on the dashboard's host it would act as whoever is
signed in to the dashboard. So hosted screens are served on this host alone
(`hosted.py`), and a kept store's pages may run scripts on this host alone
(`kept_store.py`). Some deployments serve the dashboard from the same process
as the API, which is why the request's own `Host` is what is checked.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from switch_core.gateway.origin_check import is_loopback, normalise_origin
from switch_core.plugins.manifest import PluginError

SETTING = "PLUGIN_APPS_URL"
HOSTED_PREFIX = "/apps/"
KEPT_PREFIX = "/plugins/v1/kept/"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def check_apps_url(value: str) -> str:
    """`value` as the apps address: `scheme://host[:port]` with no path, https
    except on a loopback host. Returns the normalised origin; raises
    ValueError otherwise."""
    origin = normalise_origin(value)
    parts = urlsplit(value.strip())
    if (
        origin is None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or "@" in parts.netloc
    ):
        raise ValueError(
            f"{SETTING} must be scheme://host[:port], with no path, user, query "
            f"or fragment; got {value!r}"
        )
    if parts.scheme.lower() == "http" and not is_loopback(
        (parts.hostname or "").lower()
    ):
        raise ValueError(
            f"{SETTING} may use http:// only for localhost or a loopback "
            "address; use https:// for anything else"
        )
    return origin


def apps_url_unset(what: str) -> PluginError:
    return PluginError(
        409,
        "NO_APPS_ADDRESS",
        f"{what} needs the address Switch serves plug-ins at, and this server "
        f"has none: whoever runs it sets {SETTING} to an address on a host "
        "that is not the dashboard's.",
    )


def is_apps_host(host_header: str | None, apps_url: str | None) -> bool:
    """Whether a request whose `Host` header is `host_header` came to the apps
    address. Host and port both count: in local development the apps address
    and the dashboard differ by port alone. A `Host` naming no port is on the
    apps address's scheme's default one."""
    if apps_url is None or not host_header:
        return False
    apps = urlsplit(apps_url)
    try:
        asked = urlsplit(f"//{host_header.strip()}")
        asked_port = asked.port
    except ValueError:
        return False
    default = _DEFAULT_PORTS[apps.scheme]
    return (asked.hostname or "").lower() == (apps.hostname or "").lower() and (
        asked_port or default
    ) == (apps.port or default)


def hosted_url(apps_url: str, tenant_id: str, slug: str) -> str:
    """Where the screens of the hosted plug-in `slug` of workspace
    `tenant_id` are served."""
    return f"{apps_url}{HOSTED_PREFIX}{tenant_id}/{slug}/"


def preview_url(apps_url: str, tenant_id: str, slug: str, version: int | str) -> str:
    """Where version `version` of the hosted plug-in's screens is served,
    live or not."""
    return f"{hosted_url(apps_url, tenant_id, slug)}@{version}/"


def kept_url(apps_url: str, plugin_id: str) -> str:
    """Where people's browsers reach the store Switch keeps for the plug-in
    `plugin_id`."""
    return f"{apps_url}{KEPT_PREFIX}{plugin_id}"
