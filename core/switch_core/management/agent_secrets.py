"""People's own secrets, sealed to one machine for one agent.

The owner's client seals a secret's value to the target controller's key
(`sealed_logins.py`) under the same envelope as a provider login, with an AAD
of its own: `switch-agent-secret-v1`, then each field of the grant's scope in
a fixed order, joined by `\\n`. Switch stores and relays the scope in the clear
and the envelope it cannot open; the machine rebuilds the AAD from the scope's
strings, so any change Switch made would fail to open there. The same rules
are in `@switch-console/agent-providers` (`sealed-secret.ts`).

Switch checks here only what it can: the scope's shape, and that it names the
grant it is sent for. The machine enforces the rest, the full list of
reserved variable names among it.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from switch_core.management.sealed_logins import SealedLogin, _decoded

MAX_SESSION_MAX_SECONDS = 30 * 24 * 60 * 60
MAX_NAME_LENGTH = 128
MAX_NOTE_LENGTH = 2000
# Must match MAX_SECRET_CIPHERTEXT_BYTES in console/packages/agent-providers/src/sealed-secret.ts.
MAX_SECRET_CIPHERTEXT_BYTES = 16384 * 6 + 12 + 16

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,199}")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HTTP_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_ISO_8601 = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})"
)
_HOST_LABEL = re.compile(r"(?!xn--)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# A path, then a query, of only characters WHATWG URL parsing leaves as they
# are, so a URL that matches is already what `new URL(url).href` writes.
_CANONICAL_PATH_QUERY = re.compile(
    r"/(?:[A-Za-z0-9\-._~!$&'()*+,;=:@/]|%[0-9A-Fa-f]{2})*"
    r"(?:\?(?:[A-Za-z0-9\-._~!$&()*+,;=:@/?]|%[0-9A-Fa-f]{2})*)?"
)
_DOT_SEGMENT = re.compile(r"(?:\.|%2e){1,2}", re.IGNORECASE)
_HIDDEN_FIELDS = ("url", "headerName", "headerTemplate")

Delivery = Literal["env", "file", "hidden"]


class SecretScopeError(ValueError):
    """A scope that cannot be sealed for, or does not name its grant."""


class SecretScope(BaseModel):
    """A grant's scope, as `SecretScope` in `sealed-secret.ts`."""

    model_config = ConfigDict(extra="forbid", strict=True)

    controllerId: str
    agentId: str
    secretId: str
    name: str
    delivery: Delivery
    expiresAt: str | None
    sessionMaxSeconds: int
    url: str | None = None
    headerName: str | None = None
    headerTemplate: str | None = None


def secret_name_problem(name: str) -> str | None:
    """Why `name` cannot name a secret, or None. Only the `SWITCH_` prefix of
    the reserved names is refused here; the machine refuses the rest."""
    if len(name) > MAX_NAME_LENGTH:
        return f"is longer than {MAX_NAME_LENGTH} characters"
    if not _NAME.fullmatch(name):
        return (
            "is not a variable name (letters, digits and _, not starting with a digit)"
        )
    if name.upper().startswith("SWITCH_"):
        return "is reserved for Switch"
    return None


def _url_problem(url: str) -> str | None:
    """The rule of `validateSecretScope` in `sealed-secret.ts`: an HTTPS URL
    on the default port, naming no user and no fragment, at a host name of two
    or more DNS labels (`vendorAddressProblem`), written canonically. Here a
    URL is canonical when it is lower case up to its path and has a path and
    query only of characters WHATWG leaves unescaped, without dot segments: a
    subset of what the TypeScript check accepts, so it never accepts more."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "is not a URL"
    if parts.scheme != "https" or not url.startswith("https://"):
        return "is not served over HTTPS"
    if "@" in parts.netloc or ":" in parts.netloc:
        return "names a port or a user"
    if parts.fragment or "#" in url:
        return "names a fragment"
    labels = parts.netloc.split(".")
    if (
        len(labels) < 2
        or not all(_HOST_LABEL.fullmatch(label) for label in labels)
        or labels[-1].isdigit()
    ):
        return "is not a host name Switch calls"
    if not _CANONICAL_PATH_QUERY.fullmatch(
        url.removeprefix(f"https://{parts.netloc}")
    ) or any(_DOT_SEGMENT.fullmatch(segment) for segment in parts.path.split("/")):
        return (
            "is not written canonically, with a path, as `new URL(url).href` writes it"
        )
    return None


def validate_scope(raw: dict[str, Any]) -> SecretScope:
    """The scope, if it is one a secret can be sealed for; raises
    `SecretScopeError` saying what is wrong otherwise."""
    for field, value in raw.items():
        if isinstance(value, str) and ("\r" in value or "\n" in value):
            raise SecretScopeError(f"The scope's {field} holds a line break.")
    try:
        scope = SecretScope.model_validate(raw)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
            for issue in error.errors()
        )
        raise SecretScopeError(f"The scope is not well formed: {problems}.") from None
    for field in ("controllerId", "agentId", "secretId"):
        if not _ID.fullmatch(getattr(scope, field)):
            raise SecretScopeError(f"The scope's {field} is not an id.")
    name_problem = secret_name_problem(scope.name)
    if name_problem:
        raise SecretScopeError(f"The scope's name '{scope.name}' {name_problem}.")
    if scope.expiresAt is not None:
        if not _ISO_8601.fullmatch(scope.expiresAt):
            raise SecretScopeError(
                f"The scope's expiresAt '{scope.expiresAt}' is not an ISO-8601 time."
            )
        try:
            datetime.fromisoformat(scope.expiresAt)
        except ValueError:
            raise SecretScopeError(
                f"The scope's expiresAt '{scope.expiresAt}' is not an ISO-8601 time."
            ) from None
    if not 1 <= scope.sessionMaxSeconds <= MAX_SESSION_MAX_SECONDS:
        raise SecretScopeError(
            "The scope's sessionMaxSeconds must be a whole number of seconds from "
            f"1 to {MAX_SESSION_MAX_SECONDS}, not {scope.sessionMaxSeconds}."
        )
    present = [field for field in _HIDDEN_FIELDS if field in raw]
    if scope.delivery != "hidden":
        if present:
            raise SecretScopeError(
                f"A secret delivered as {scope.delivery} names no url or header "
                f"({', '.join(present)})."
            )
        return scope
    if scope.url is None or scope.headerName is None or scope.headerTemplate is None:
        raise SecretScopeError(
            "A hidden secret names its url, headerName and headerTemplate."
        )
    url_problem = _url_problem(scope.url)
    if url_problem:
        raise SecretScopeError(f"The scope's url '{scope.url}' {url_problem}.")
    if not _HTTP_TOKEN.fullmatch(scope.headerName):
        raise SecretScopeError(
            f"The scope's headerName '{scope.headerName}' is not an HTTP header name."
        )
    if f"{{{scope.name}}}" not in scope.headerTemplate:
        raise SecretScopeError(
            f"The scope's headerTemplate does not hold {{{scope.name}}}."
        )
    return scope


class SealedSecret(SealedLogin):
    """A secret's value as the owner's client sealed it: a login's envelope,
    with the ciphertext limit of the largest value a secret may hold."""

    @field_validator("ciphertext")
    @classmethod
    def _fits(cls, value: str) -> str:
        size = len(_decoded(value, "ciphertext"))
        if size <= 16 or size > MAX_SECRET_CIPHERTEXT_BYTES:
            raise ValueError(
                f"the ciphertext must be more than its tag and at most "
                f"{MAX_SECRET_CIPHERTEXT_BYTES} bytes"
            )
        return value


class CreateSecretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    note: str = Field(max_length=MAX_NOTE_LENGTH)
    expires_at: AwareDatetime | None


class SecretNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(max_length=MAX_NOTE_LENGTH)


class SecretExpiryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expires_at: AwareDatetime | None


class PutSecretGrantRequest(BaseModel):
    """`scope` is kept as sent, so it is read as a plain object and checked
    with `validate_scope`."""

    model_config = ConfigDict(extra="forbid")

    delivery: Delivery
    scope: dict[str, Any]
    sealed: SealedSecret


class DeliveredGrant(BaseModel):
    """A grant a session was given, at the revision the machine read."""

    model_config = ConfigDict(extra="forbid")

    grant_id: str = Field(min_length=1, max_length=200)
    revision: int


class SecretDeliveriesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=200)
    deliveries: list[DeliveredGrant] = Field(min_length=1, max_length=100)
