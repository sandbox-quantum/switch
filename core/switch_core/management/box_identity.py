"""A box's proof, at enrollment, that it is its machine's own pod.

The box's pod carries a projected service-account token for an audience of
its own (`AUDIENCE`), mounted in its controller container alone. Core checks
it against the cluster issuer's signing keys and against what Core itself
recorded: the box's namespace, never anything the box or the box workers say,
and the pod (`visibility.box_provision.box_pod_may_enroll`). So a one-time
enrollment code alone enrolls no box.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import jwt
from jwt import PyJWKClient

logger = logging.getLogger(__name__)

AUDIENCE = "switch-box-enroll"
SERVICE_ACCOUNT = "box"
# The box StatefulSet (`box`) runs one replica.
POD_NAME = "box-0"
MAX_TOKEN_CHARS = 8192
# The box asks for 600 seconds; anything much longer is not the box's token.
MAX_LIFETIME = timedelta(hours=1)
LEEWAY_SECONDS = 30
ALGORITHMS = ["RS256", "ES256"]


class BoxIdentityRefused(Exception):
    """The proof is not this box's pod. The message says why, for the log,
    and never carries the token."""


@dataclass(frozen=True)
class BoxPod:
    uid: str
    issued_at: datetime


def jwks_client(issuer: str) -> PyJWKClient:
    """The issuer's signing keys, found through its OIDC discovery document."""
    discovery = httpx.get(
        f"{issuer.rstrip('/')}/.well-known/openid-configuration", timeout=10
    )
    discovery.raise_for_status()
    return PyJWKClient(discovery.json()["jwks_uri"], cache_keys=True, timeout=10)


class BoxIdentity:
    """`required_after`: until then a box may still enroll with no proof (the
    move-over). Unset, proof is required once an `issuer` is configured, and
    not before, so a server upgraded without one keeps enrolling its boxes
    (warned and counted). `issuer` None verifies nothing: every proof is
    refused, and so is every enrollment once `required_after` has passed."""

    def __init__(
        self,
        *,
        issuer: str | None,
        required_after: datetime | None,
        keys_for: Callable[[str], PyJWKClient],
    ) -> None:
        self.issuer = issuer
        self.required_after = required_after
        self._keys_for = keys_for
        self._keys: PyJWKClient | None = None

    def required(self, now: datetime) -> bool:
        if self.required_after is None:
            return self.issuer is not None
        return now >= self.required_after

    async def verify(self, token: str, namespace: str) -> BoxPod:
        if self.issuer is None:
            logger.error(
                "A box enrolled with an identity proof, but box_identity_issuer is not "
                "set in the hosted controller config, so it is refused."
            )
            raise BoxIdentityRefused("no box_identity_issuer is configured")
        return await asyncio.to_thread(self._verify, token, self.issuer, namespace)

    def _verify(self, token: str, issuer: str, namespace: str) -> BoxPod:
        try:
            if self._keys is None:
                self._keys = self._keys_for(issuer)
            key = self._keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                audience=AUDIENCE,
                issuer=issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except (
            jwt.PyJWKClientConnectionError,
            httpx.HTTPError,
            KeyError,
            ValueError,
        ) as error:
            logger.error(
                "Could not read the box identity issuer's signing keys (%s); box "
                "enrollment is refused until they can be read.",
                type(error).__name__,
            )
            raise BoxIdentityRefused("the issuer's keys could not be read") from None
        except jwt.PyJWTError as error:
            raise BoxIdentityRefused(type(error).__name__) from None
        k8s = claims.get("kubernetes.io")
        pod = k8s.get("pod") if isinstance(k8s, dict) else None
        if (
            claims["sub"] != f"system:serviceaccount:{namespace}:{SERVICE_ACCOUNT}"
            or not isinstance(k8s, dict)
            or k8s.get("namespace") != namespace
        ):
            raise BoxIdentityRefused("not this box's namespace and account")
        if (
            not isinstance(pod, dict)
            or pod.get("name") != POD_NAME
            or not isinstance(pod.get("uid"), str)
            or not pod["uid"]
        ):
            raise BoxIdentityRefused("not the box's pod")
        if claims["exp"] - claims["iat"] > MAX_LIFETIME.total_seconds():
            raise BoxIdentityRefused("a token that lives too long")
        return BoxPod(pod["uid"], datetime.fromtimestamp(claims["iat"], UTC))
