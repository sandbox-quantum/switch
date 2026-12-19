"""Web apps besides the dashboard that sign people in with Switch's own
sign-in, and where a single sign-on started from one lands.

`GATEWAY_CLIENT_APP_URLS` lists each app's base URL, where it is served on
Switch's site (`http://localhost:5174/` for the design playground in
development). A sign-in through an identity provider started with `next` set
to an address under one of them lands there once signed in, rather than on the
dashboard (`oidc_routes._landing`). Each one's origin is also one of the
server's own for the Origin check (`origin_check.allowed_origins`), so its
password sign-in and its changes pass too.

An address is under a base when its scheme, host and port are the base's
exactly and its path starts with the base's path, which always ends with `/`:
`/playground/` never matches `/playgroundevil`. Anything naming a user,
holding a backslash, a control character or a `.` or `..` path segment
(percent-encoded or not) is refused, so the browser can never be sent
anywhere else on the site, nor off it.
"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

from switch_core.gateway.origin_check import is_loopback, normalise_origin

MAX_CLIENT_APPS = 20
# The longest `next` any sign-in takes, a dashboard page or a client app's
# address.
NEXT_MAX_LENGTH = 2048


def _unsafe_character(value: str) -> str | None:
    """Why `value` cannot be an address a browser is sent to as written: a
    browser drops a tab or a newline from an address, and reads a backslash
    as a slash."""
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return "contains a control character"
    if any(c.isspace() for c in value):
        return "contains a space"
    if "\\" in value:
        return "contains a backslash"
    return None


def _has_dot_segment(path: str) -> bool:
    # Decoded first: a browser reads `%2e%2e` as `..`.
    return any(segment in (".", "..") for segment in unquote(path).split("/"))


def check_client_app_url(entry: str) -> str:
    """One `GATEWAY_CLIENT_APP_URLS` entry: an absolute `http(s)://host[:port]/path/`
    base URL ending with `/`, with no user, query or fragment, and plain
    `http://` only for a loopback host, as `GATEWAY_EXTRA_ORIGINS` allows.
    Returns it with its scheme and host in lower case and a default port
    dropped; raises ValueError otherwise."""

    def refused(reason: str) -> ValueError:
        return ValueError(f"GATEWAY_CLIENT_APP_URLS entry {entry!r} {reason}")

    unsafe = _unsafe_character(entry)
    if unsafe is not None:
        raise refused(unsafe)
    origin = normalise_origin(entry)
    if origin is None:
        raise refused("must be an absolute http:// or https:// URL")
    parts = urlsplit(entry)
    if "@" in parts.netloc:
        raise refused("must not name a user")
    if "?" in entry or "#" in entry:
        raise refused("must have no query or fragment")
    if not parts.path.endswith("/"):
        raise refused("must end with /")
    if _has_dot_segment(parts.path):
        raise refused("must have no . or .. path segment")
    if parts.scheme.lower() == "http" and not is_loopback(
        (parts.hostname or "").lower()
    ):
        raise refused(
            "may use http:// only for localhost or a loopback address; use "
            "https:// for anything else"
        )
    return f"{origin}{parts.path}"


def client_app_location(value: str, bases: list[str]) -> str:
    """`value` as an address under one of `bases` (each already checked,
    `check_client_app_url`), query kept and fragment dropped, rebuilt from
    its parsed parts; ValueError saying why otherwise."""
    if len(value) > NEXT_MAX_LENGTH:
        raise ValueError(f"next is longer than {NEXT_MAX_LENGTH} characters")
    unsafe = _unsafe_character(value)
    if unsafe is not None:
        raise ValueError(f"next {unsafe}")
    origin = normalise_origin(value)
    if origin is None:
        raise ValueError("next is neither a dashboard page nor an absolute URL")
    parts = urlsplit(value)
    if "@" in parts.netloc:
        raise ValueError("next names a user")
    if _has_dot_segment(parts.path):
        raise ValueError("next has a . or .. path segment")
    for base in bases:
        base_path = urlsplit(base).path
        if origin == normalise_origin(base) and parts.path.startswith(base_path):
            query = f"?{parts.query}" if parts.query else ""
            return f"{origin}{parts.path}{query}"
    raise ValueError(
        f"next is not under any of GATEWAY_CLIENT_APP_URLS: {origin}{parts.path}"
    )
