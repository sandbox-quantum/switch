"""The generic adapter for a vendor whose people paste a key rather than sign in.

The catalog entry (`auth.api_key`) names the fields a person pastes (the key,
or several, as Datadog's API and application keys) and picks (a site), and the
call that checks them. The connection's secret holds them as the token a
session host is handed: compact JSON, `{"secret": {...}, "public": {...}}`, so
the host puts each field where the entry's templates say (an MCP request's
headers, a CLI run's environment) and redacts every secret one.

A key is the owner's own and does not expire, so nothing is refreshed and
nothing can be revoked: disconnecting forgets it, and only the vendor can
revoke it. For the same reason it is never handed to an agent: whatever ran
beside the agent could keep it for good, and neither a removed grant nor a
disconnect would end it. The catalog says so (`token.max_lifetime: null`),
and the broker refuses before it gets here.

An entry that mints (`auth.api_key.mint`) is the exception: the person pastes
a client credential (a client ID and secret), which Core keeps and exchanges
for a token that lasts an hour or less at each issue. Only that token, as the
`access_token` field beside the public ones, reaches a session host, so the
credential never leaves Core and what was handed out ends within the hour.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from switch_core.connections.adapters import (
    AccessToken,
    ConnectionNotRevocable,
    ConnectionSecret,
    IssuedToken,
    IssueRequest,
    ReauthorizationRequiredError,
    ServiceAdapterError,
    ServiceUnavailableError,
)
from switch_core.connections.loader import (
    MINTED_FIELD,
    AccessLevel,
    ApiKeyField,
    ApiKeyMint,
    ApiKeySignIn,
    ConnectionDefinition,
    fits_placement,
    render,
    url_placements,
)

# A key may carry any printable character but a space, which keeps it a
# single header value or argument; longer than this is not a key.
FIELD_VALUE_RE = re.compile(r"^[\x21-\x7e]{1,1024}$")
MAX_IDENTITY_BYTES = 256 * 1024
# A vendor that hands back the token it already minted (Marketo does, with
# what is left of its hour) may have little of it left. Less than this is not
# handed out: the agent asks again once the vendor mints a new one. A session
# host keeps using the token it holds while more than a minute is left, so an
# agent goes without for about the last minute of each token's life.
MIN_MINTED_LIFETIME = timedelta(minutes=2)


class InvalidKeyError(ServiceAdapterError):
    """The fields are malformed, or the vendor refused the key."""


class MintRefusedError(InvalidKeyError):
    """The vendor would not mint a token with the pasted credential."""


@dataclass(frozen=True)
class Minted:
    """A token the vendor minted, and its answer, for whose it is."""

    token: str
    expires_in: int
    answer: dict[str, Any]


@dataclass(frozen=True)
class HeldToken:
    """A token minted for a connection, held until it expires, because the
    vendor hands back the same one until then."""

    token: str
    expires_at: datetime


@dataclass(frozen=True)
class KeyIdentity:
    account_id: str
    label: str


def credential_token(secret: Mapping[str, str], public: Mapping[str, str]) -> str:
    """A pasted credential as a session host is handed it: compact JSON of
    its secret fields and its public ones (a site)."""
    return json.dumps(
        {"secret": dict(secret), "public": dict(public)},
        separators=(",", ":"),
        sort_keys=True,
    )


def key_token(sign_in: ApiKeySignIn, values: dict[str, str]) -> str:
    """The token a session host is handed: the fields, split by secrecy."""
    return credential_token(
        {f.name: values[f.name] for f in sign_in.fields if f.secret},
        {f.name: values[f.name] for f in sign_in.fields if not f.secret},
    )


def checked_fields(
    name: str,
    fields: list[ApiKeyField],
    submitted: Mapping[str, str],
    placements: Mapping[str, set[str]],
) -> dict[str, str]:
    """The submitted fields, each as `fields` allows, and nothing else: a
    choice among its choices, a pattern field to its pattern and to where
    `placements` says the entry's URLs put it, a secret one line of printable
    characters. `name` is the service's, for the refusal."""
    expected = {field.name: field for field in fields}
    unknown = sorted(set(submitted) - set(expected))
    if unknown:
        raise InvalidKeyError(f"{name} takes no field named {', '.join(unknown)}.")
    values: dict[str, str] = {}
    for field_name, field in expected.items():
        value = submitted.get(field_name, "").strip()
        if not value:
            raise InvalidKeyError(f"{field.label} is required.")
        if field.choices is not None:
            if value not in field.choices:
                raise InvalidKeyError(
                    f"{field.label} must be one of {', '.join(field.choices)}."
                )
        elif field.pattern is not None:
            places = placements.get(field_name, set())
            if (
                not FIELD_VALUE_RE.fullmatch(value)
                or not re.fullmatch(field.pattern, value)
                or not fits_placement(value, places)
            ):
                raise InvalidKeyError(f"{field.label} is not in the form {name} uses.")
        elif not FIELD_VALUE_RE.fullmatch(value):
            raise InvalidKeyError(
                f"{field.label} must be one line of printable characters, "
                "without spaces."
            )
        values[field_name] = value
    return values


def secret_digest(values: list[str]) -> str:
    """A pasted credential's SHA-256, which stands for its account where the
    vendor will not say whose it is."""
    return hashlib.sha256("\0".join(values).encode()).hexdigest()


def _oauth_error(response: httpx.Response) -> str | None:
    """The `error` code of an OAuth error answer, where it is one."""
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, str) else None


async def _first_message(response: httpx.Response) -> Any:
    """The first JSON-RPC message of an MCP answer, as JSON or the first
    `data:` line of an event stream; None where there is none to read. The
    stream may stay open after it, so no more is read, and at most
    `MAX_IDENTITY_BYTES` in all."""
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    read = 0
    if kind == "application/json":
        body = b""
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_IDENTITY_BYTES:
                return None
        try:
            return json.loads(body)
        except ValueError:
            return None
    if kind == "text/event-stream":
        async for line in response.aiter_lines():
            read += len(line) + 1
            if read > MAX_IDENTITY_BYTES:
                return None
            if line.startswith("data:"):
                try:
                    return json.loads(line.removeprefix("data:").strip())
                except ValueError:
                    return None
    return None


def _path_value(document: Any, path: str) -> Any:
    value = document
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class ApiKeyAdapter:
    read_only = False

    def __init__(self, definition: ConnectionDefinition, http: httpx.AsyncClient):
        sign_in = definition.auth.api_key
        if definition.adapter != "api_key" or sign_in is None:
            raise ValueError(f"{definition.slug} is not a complete api_key entry.")
        self._name = definition.name
        self._sign_in = sign_in
        self._http = http
        # Only what is minted is handed to an agent; a key never is.
        self.can_issue = sign_in.mint is not None
        self._mcp_server = None if definition.mcp is None else definition.mcp.servers[0]
        # By a digest of the stored fields, so a replaced credential mints anew.
        self._held: dict[str, HeldToken] = {}
        # Where each pattern field lands in the entry's URLs.
        self._placements: dict[str, set[str]] = {}
        urls = [
            call.url for call in (sign_in.identity, sign_in.mint) if call is not None
        ]
        if definition.mcp is not None:
            urls += [server.url for server in definition.mcp.servers]
        for url in urls:
            for name, places in url_placements(url).items():
                self._placements.setdefault(name, set()).update(places)

    def current_client_id(self, choices: Mapping[str, str]) -> str | None:
        return None

    def checked_fields(self, submitted: dict[str, str]) -> dict[str, str]:
        """The submitted fields, each as the entry allows, and nothing else."""
        return checked_fields(
            self._name, self._sign_in.fields, submitted, self._placements
        )

    async def identify(self, values: dict[str, str]) -> KeyIdentity:
        """Check the key with the vendor and say whose it is.

        The answer is read only for the account's id and label; a refusal is
        the person's to fix, so it says which fields to check. An entry that
        mints is checked by minting a token and trying it at its first MCP
        server (`_identify_minted`).
        """
        if self._sign_in.mint is not None:
            return await self._identify_minted(self._sign_in.mint, values)
        identity = self._sign_in.identity
        # The loader holds an entry that does not mint to an identity call.
        assert identity is not None
        request = self._http.build_request(
            identity.method,
            render(identity.url, values),
            headers={
                **{
                    name: render(value, values)
                    for name, value in identity.headers.items()
                },
                "Accept": "application/json",
            },
            json=identity.body,
        )
        try:
            response = await self._http.send(request, follow_redirects=False)
        except httpx.HTTPError:
            raise ServiceUnavailableError(
                f"{self._name} could not be reached to check the key. Please try again."
            ) from None
        if response.status_code == 429 or response.status_code >= 500:
            raise ServiceUnavailableError(
                f"{self._name} is unavailable (HTTP {response.status_code}). "
                "Please try again."
            )
        if response.status_code in (401, 403):
            raise InvalidKeyError(
                f"{self._name} refused the key (HTTP {response.status_code}). Check "
                "that it is right, still active, and allowed to do what the agent "
                "needs."
            )
        if response.status_code != 200:
            raise InvalidKeyError(
                f"{self._name} would not check the key (HTTP {response.status_code})."
            )
        account_id, label = self._read_identity(response, values)
        return KeyIdentity(account_id, label)

    def _read_identity(
        self, response: httpx.Response, values: dict[str, str]
    ) -> tuple[str, str]:
        identity = self._sign_in.identity
        assert identity is not None
        body: Any = None
        if identity.account_id is not None or identity.label is not None:
            if len(response.content) > MAX_IDENTITY_BYTES:
                raise InvalidKeyError(f"{self._name}'s answer is too large.")
            try:
                body = response.json()
            except ValueError:
                raise InvalidKeyError(
                    f"{self._name}'s answer is not JSON, so whose key it is is unknown."
                ) from None
        if identity.account_id is None:
            account_id = secret_digest(
                [values[f.name] for f in self._sign_in.fields if f.secret]
            )
        else:
            found = _path_value(body, identity.account_id)
            if type(found) is int:
                found = str(found)
            if not isinstance(found, str) or not found:
                raise InvalidKeyError(f"{self._name} did not name the key's account.")
            account_id = found
        label: Any = (
            None if identity.label is None else _path_value(body, identity.label)
        )
        if not isinstance(label, str) or not label:
            choices = [values[f.name] for f in self._sign_in.fields if not f.secret]
            label = " · ".join([f"{self._name} key", *choices])
        return account_id, label

    # ── Minting ──────────────────────────────────────────────────────────────

    def _credential_words(self) -> str:
        labels = [field.label for field in self._sign_in.fields if field.secret]
        return " and ".join(labels)

    def _check_words(self) -> str:
        others = [field.label for field in self._sign_in.fields if not field.secret]
        if not others:
            return "Check them."
        return f"Check them and the {' and '.join(others)}."

    async def _mint(self, mint: ApiKeyMint, values: Mapping[str, str]) -> Minted:
        """A token from the vendor for the pasted credential: a POST of the
        entry's form to its token URL, redirects not followed. A refusal is
        `MintRefusedError`."""
        request = self._http.build_request(
            "POST",
            render(mint.url, values),
            data={name: render(value, values) for name, value in mint.form.items()},
            headers={"Accept": "application/json"},
        )
        try:
            response = await self._http.send(request, follow_redirects=False)
        except httpx.HTTPError:
            raise ServiceUnavailableError(
                f"Can't reach {self._name}. Try again."
            ) from None
        status = response.status_code
        if status == 429 or status >= 500:
            raise ServiceUnavailableError(f"{self._name} isn't responding. Try again.")
        if status in (401, 403) or (
            status == 400 and _oauth_error(response) == "invalid_client"
        ):
            raise MintRefusedError(
                f"{self._name} rejected the {self._credential_words()}. "
                f"{self._check_words()}"
            )
        if status != 200:
            # Not a refusal of the credential: the call itself is not what the
            # vendor takes, so nothing is marked for pasting again.
            raise ServiceAdapterError(f"{self._name} couldn't create an access token.")
        if len(response.content) > MAX_IDENTITY_BYTES:
            raise ServiceAdapterError(f"{self._name} sent back an unexpected response.")
        try:
            answer = response.json()
        except ValueError:
            answer = None
        token = answer.get("access_token") if isinstance(answer, dict) else None
        expires_in = answer.get("expires_in") if isinstance(answer, dict) else None
        if (
            not isinstance(token, str)
            or not FIELD_VALUE_RE.fullmatch(token)
            or type(expires_in) is not int
            or expires_in <= 0
        ):
            raise ServiceAdapterError(f"{self._name} sent back an unexpected response.")
        assert isinstance(answer, dict)
        return Minted(token, expires_in, answer)

    def _minted_headers(self, minted: str, public: Mapping[str, str]) -> dict[str, str]:
        assert self._mcp_server is not None and self._mcp_server.headers is not None
        fields = {**public, MINTED_FIELD: minted}
        return {
            name: render(value, fields)
            for name, value in self._mcp_server.headers.items()
        }

    async def _identify_minted(
        self, mint: ApiKeyMint, values: dict[str, str]
    ) -> KeyIdentity:
        """Mint a token, then make an MCP `initialize` with it at the entry's
        first server: a vendor may mint for a credential its MCP server does
        not take. Named by the token answer (`mint.account_id`, `mint.label`),
        after the public fields, which pick the vendor's tenant."""
        minted = await self._mint(mint, values)
        public = self.choices(values)
        assert self._mcp_server is not None
        request = self._http.build_request(
            "POST",
            render(self._mcp_server.url, public),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "switch", "version": "1.0.0"},
                },
            },
            headers={
                **self._minted_headers(minted.token, public),
                "Accept": "application/json, text/event-stream",
            },
        )
        unreachable = ServiceUnavailableError(
            f"Can't reach {self._name}'s MCP server. Try again."
        )
        try:
            response = await self._http.send(
                request, follow_redirects=False, stream=True
            )
        except httpx.HTTPError:
            raise unreachable from None
        try:
            status = response.status_code
            if status == 429 or status >= 500:
                raise ServiceUnavailableError(
                    f"Can't reach {self._name}'s MCP server. Try again."
                )
            if status in (401, 403):
                explained = next(
                    (text for code, text in mint.refusals.items() if code == status),
                    None,
                )
                raise InvalidKeyError(
                    explained or f"{self._name}'s MCP server rejected the access token."
                )
            if status != 200:
                raise ServiceAdapterError("The MCP check failed, so nothing was saved.")
            try:
                message = await _first_message(response)
            except httpx.HTTPError:
                raise unreachable from None
        finally:
            await response.aclose()
        if not isinstance(message, dict) or not isinstance(message.get("result"), dict):
            # Some servers refuse a credential with a JSON-RPC error and a 200.
            raise InvalidKeyError("The MCP check failed, so nothing was saved.")
        found = (
            None
            if mint.account_id is None
            else _path_value(minted.answer, mint.account_id)
        )
        if type(found) is int:
            found = str(found)
        if mint.account_id is not None and (not isinstance(found, str) or not found):
            raise InvalidKeyError(
                f"{self._name} didn't say which account these keys belong to."
            )
        account = (
            found
            if isinstance(found, str)
            else secret_digest(
                [values[f.name] for f in self._sign_in.fields if f.secret]
            )
        )
        label: Any = (
            None if mint.label is None else _path_value(minted.answer, mint.label)
        )
        if not isinstance(label, str) or not label:
            label = f"{self._name} API user"
        return KeyIdentity(
            ":".join([*public.values(), account]), " · ".join([label, *public.values()])
        )

    def _stored(self, token: str) -> dict[str, str]:
        """The fields a connection's token holds, secret and public."""
        try:
            parsed = json.loads(token)
            values = {**parsed["secret"], **parsed["public"]}
        except (ValueError, KeyError, TypeError):
            values = None
        if (
            not isinstance(values, dict)
            or set(values) != self._sign_in.field_names()
            or not all(isinstance(value, str) for value in values.values())
        ):
            raise ReauthorizationRequiredError(f"Reconnect {self._name}.")
        try:
            return self.checked_fields(values)
        except InvalidKeyError:
            raise ReauthorizationRequiredError(f"Reconnect {self._name}.") from None

    def secret(self, values: dict[str, str]) -> ConnectionSecret:
        """What the connection stores: the token a session host is handed."""
        return ConnectionSecret({"access_token": key_token(self._sign_in, values)})

    def choices(self, values: dict[str, str]) -> dict[str, str]:
        """The fields picked from a list (a site), which are not secret."""
        return {f.name: values[f.name] for f in self._sign_in.fields if not f.secret}

    # ── ServiceAdapter ───────────────────────────────────────────────────────

    async def refresh(self, secret: ConnectionSecret) -> ConnectionSecret:
        # The catalog's refresh is none, so the broker never asks.
        raise ServiceAdapterError(f"A {self._name} key is not refreshed.")

    async def check_grant(
        self, access_token: str, request: IssueRequest
    ) -> dict[str, Any]:
        if request.resources:
            raise ServiceAdapterError(
                f"A {self._name} grant reaches the whole key; it names no resources."
            )
        return {}

    async def issue(self, access: AccessToken, request: IssueRequest) -> IssuedToken:
        """A token minted with the connection's credential, and the public
        fields beside it: never the credential itself. A credential the
        vendor now refuses must be pasted again."""
        mint = self._sign_in.mint
        if mint is None:
            raise ServiceAdapterError(
                f"A {self._name} key does not expire, so it is never handed to an "
                "agent."
            )
        values = self._stored(access.token)
        held = await self._held_token(mint, values)
        if held.expires_at - datetime.now(UTC) < MIN_MINTED_LIFETIME:
            raise ServiceUnavailableError("Try again in a few minutes.")
        return IssuedToken(
            token=credential_token({MINTED_FIELD: held.token}, self.choices(values)),
            expires_at=held.expires_at,
            resources={},
            revocable=False,
        )

    async def _held_token(
        self, mint: ApiKeyMint, values: Mapping[str, str]
    ) -> HeldToken:
        """The token minted for these fields, minted again only once the one
        held has expired: until then the vendor would hand back the same one,
        and every call counts against its API limit. A credential revoked at
        the vendor is found once the held token expires."""
        now = datetime.now(UTC)
        for stale in [d for d, h in self._held.items() if h.expires_at <= now]:
            del self._held[stale]
        digest = secret_digest([f"{name}={values[name]}" for name in sorted(values)])
        held = self._held.get(digest)
        if held is not None:
            return held
        try:
            minted = await self._mint(mint, values)
        except MintRefusedError as error:
            raise ReauthorizationRequiredError(str(error)) from None
        held = HeldToken(minted.token, now + timedelta(seconds=minted.expires_in))
        self._held[digest] = held
        return held

    async def revoke_issued(self, token: str) -> None:
        raise ServiceAdapterError(
            f"A {self._name} key is the owner's own and cannot be revoked alone."
        )

    async def revoke_connection(self, secret: ConnectionSecret, method: str) -> bool:
        if self._sign_in.mint is not None:
            raise ConnectionNotRevocable(
                f"Switch deleted your {self._name} keys but can't revoke them. "
                "Agents keep access for up to an hour. To cut access now, reset "
                f"the secret in {self._name}."
            )
        raise ConnectionNotRevocable(
            f"Switch has forgotten the {self._name} key but cannot revoke it. "
            f"Revoke it in {self._name} if it should stop working."
        )

    def summary(
        self, agent_name: str, access: AccessLevel, resources: dict[str, Any]
    ) -> str:
        if self._sign_in.mint is not None:
            return (
                f"{agent_name} acts as the {self._name} API user, with that "
                "user's permissions."
            )
        return f"{agent_name} uses {self._name} with your key, as far as it allows."
