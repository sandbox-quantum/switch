"""Object storage client abstraction for skill file bytes.

Provides:
- :func:`build_skill_object_key`, :func:`build_tenant_prefix`, and
  :func:`build_probe_key` for validated, workspace-isolated key construction.
- :class:`ObjectClient` protocol.
- :class:`InMemoryObjectClient` for deterministic tests with failure/blocking
  injection.
- :class:`S3ObjectClient` backed by ``boto3`` on a dedicated 16-thread pool.
  ``boto3`` and ``botocore`` are imported lazily inside ``S3ObjectClient`` so
  deployments without S3 configured never import them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import re
import secrets
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

_S3_CONNECT_TIMEOUT_SECONDS = 2
_S3_READ_TIMEOUT_SECONDS = 5
_S3_MAX_ATTEMPTS = 2
_S3_THREAD_POOL_WORKERS = 16
_S3_DELETE_BATCH_SIZE = 1000

_MISCONFIGURED_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AllAccessDisabled",
        "NoSuchBucket",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "InvalidBucketName",
        "AccountProblem",
        "KMS.NotFoundException",
        "KMS.DisabledException",
        "KMS.InvalidKeyUsageException",
    }
)
_NOT_FOUND_ERROR_CODES = frozenset({"NoSuchKey", "NotFound"})
_STS_OPERATIONS = frozenset(
    {
        "AssumeRole",
        "AssumeRoleWithWebIdentity",
        "GetFederationToken",
        "GetSessionToken",
    }
)
_STS_UNAVAILABLE_CODES = frozenset(
    {
        "InvalidIdentityToken",
        "IDPCommunicationError",
        "IDPRejectedClaim",
        "ExpiredToken",
        "ExpiredTokenException",
        "RegionDisabledException",
    }
)
_PROBE_DEADLINE_SECONDS = 10.0


class ObjectStorageError(RuntimeError):
    """Base error for skill object storage operations."""


class ObjectNotFoundError(ObjectStorageError):
    """Raised when an object key does not exist (404 / NoSuchKey)."""


class ObjectCorruptError(ObjectStorageError):
    """Raised when a single object cannot be decrypted/restored or fails integrity checks."""


class ObjectStorageUnavailableError(ObjectStorageError):
    """Raised when object storage cannot be reached, timed out, or failed."""


class ObjectStorageMisconfiguredError(ObjectStorageUnavailableError):
    """Raised when object storage fails due to static misconfiguration (refuses startup)."""


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    key: str
    size_bytes: int
    last_modified: datetime | None = None


def normalize_skill_s3_prefix(prefix: str | None) -> str:
    """Validate and normalize ``SKILL_S3_PREFIX`` (stripping trailing ``/``)."""
    if prefix is None:
        return ""
    cleaned = prefix.strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.startswith("/"):
        raise ValueError("SKILL_S3_PREFIX must not start with '/'.")
    if "//" in cleaned:
        raise ValueError("SKILL_S3_PREFIX must not contain '//'.")
    if not _PREFIX_RE.fullmatch(cleaned):
        raise ValueError(
            "SKILL_S3_PREFIX may contain only letters, digits, '.', '_', '-', and '/'."
        )
    if any(part == ".." for part in cleaned.split("/")):
        raise ValueError("SKILL_S3_PREFIX must not contain '..'.")
    return cleaned


def validate_skill_s3_bucket(bucket: str) -> str:
    cleaned = bucket.strip()
    if not _BUCKET_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"SKILL_S3_BUCKET ({bucket!r}) is not a valid S3 bucket name.")
    return cleaned


def validate_skill_s3_endpoint_url(endpoint_url: str, *, allow_insecure: bool) -> str:
    cleaned = endpoint_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            "SKILL_S3_ENDPOINT_URL must be a valid http:// or https:// URL."
        )
    if parsed.scheme == "http" and not allow_insecure:
        host = parsed.hostname.lower()
        is_loopback = host == "localhost"
        if not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                is_loopback = False
        if not is_loopback:
            raise ValueError(
                "SKILL_S3_ENDPOINT_URL uses plain http:// on a non-loopback host; "
                "use https:// or set SKILL_S3_ALLOW_INSECURE_ENDPOINT=true."
            )
    return cleaned


def _validate_tenant_id(tenant_id: str) -> str:
    if "/" in tenant_id or "\\" in tenant_id or ".." in tenant_id:
        raise ValueError(f"Invalid tenant_id for object key: {tenant_id!r}")
    try:
        parsed = uuid.UUID(tenant_id)
    except ValueError as exc:
        raise ValueError(
            f"Invalid UUID tenant_id for object key: {tenant_id!r}"
        ) from exc
    if str(parsed) != tenant_id.lower():
        raise ValueError(f"Non-canonical UUID tenant_id for object key: {tenant_id!r}")
    return tenant_id


def build_skill_object_key(prefix: str, tenant_id: str, digest: str) -> str:
    """Build ``<prefix>/<tenant_id>/<sha256>`` (or ``<tenant_id>/<sha256>``)."""
    clean_prefix = normalize_skill_s3_prefix(prefix)
    clean_tenant = _validate_tenant_id(tenant_id)
    if not _SHA256_HEX_RE.fullmatch(digest):
        raise ValueError(
            f"Invalid SHA-256 digest for object key: expected 64 lowercase hex chars, got {digest!r}"
        )
    if clean_prefix:
        return f"{clean_prefix}/{clean_tenant}/{digest}"
    return f"{clean_tenant}/{digest}"


def build_tenant_prefix(prefix: str, tenant_id: str) -> str:
    """Build ``<prefix>/<tenant_id>/`` (or ``<tenant_id>/``) with trailing slash."""
    clean_prefix = normalize_skill_s3_prefix(prefix)
    clean_tenant = _validate_tenant_id(tenant_id)
    if clean_prefix:
        return f"{clean_prefix}/{clean_tenant}/"
    return f"{clean_tenant}/"


def build_probe_key(prefix: str, token: str | None = None) -> str:
    """Build ``<prefix>/.probe/<random>`` (or ``.probe/<random>``)."""
    clean_prefix = normalize_skill_s3_prefix(prefix)
    tok = token or secrets.token_hex(16)
    if clean_prefix:
        return f"{clean_prefix}/.probe/{tok}"
    return f".probe/{tok}"


class ObjectClient(Protocol):
    async def put(
        self,
        key: str,
        data: bytes,
        *,
        sha256_hex: str | None = None,
        deadline: float | None = None,
    ) -> None: ...

    async def get(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
        deadline: float | None = None,
    ) -> bytes: ...

    async def delete_many(
        self, keys: Sequence[str], *, deadline: float | None = None
    ) -> list[str]: ...

    async def list(
        self, prefix: str, *, deadline: float | None = None
    ) -> list[ObjectInfo]: ...


async def probe_object_client(
    client: ObjectClient,
    prefix: str = "",
    *,
    timeout_seconds: float = _PROBE_DEADLINE_SECONDS,
) -> None:
    """Verify put, get, list, and delete permissions within ``timeout_seconds``."""
    deadline = time.monotonic() + timeout_seconds
    key = build_probe_key(prefix)
    payload = b"switch-skill-storage-probe"
    digest = hashlib.sha256(payload).hexdigest()
    created = False
    deleted = False
    try:
        await client.put(key, payload, sha256_hex=digest, deadline=deadline)
        created = True
        try:
            fetched = await client.get(
                key, max_bytes=len(payload) + 1, deadline=deadline
            )
        except ObjectNotFoundError as exc:
            raise ObjectStorageMisconfiguredError(
                "Skill storage probe read-back returned NotFound immediately after put."
            ) from exc
        if fetched != payload:
            raise ObjectStorageUnavailableError(
                "Skill storage probe read back mismatched bytes."
            )
        list_prefix = key.rsplit("/", 1)[0] + "/"
        await client.list(list_prefix, deadline=deadline)
        failed = await client.delete_many([key], deadline=deadline)
        if failed:
            raise ObjectStorageMisconfiguredError(
                f"Skill storage probe delete failed for {key!r} "
                "(check s3:DeleteObject permission)."
            )
        deleted = True
    finally:
        if created and not deleted:
            try:
                await client.delete_many([key], deadline=deadline)
            except Exception:
                # Best-effort cleanup when an earlier probe step failed; stale
                # probe objects are swept by `sweep`.
                pass


class InMemoryObjectClient:
    """Deterministic in-memory :class:`ObjectClient` for tests, with optional hooks."""

    def __init__(
        self,
        *,
        on_put: Callable[[str, bytes], Any] | None = None,
        on_get: Callable[[str], Any] | None = None,
        on_delete: Callable[[list[str]], Any] | None = None,
        on_list: Callable[[str], Any] | None = None,
    ) -> None:
        self.objects: dict[str, tuple[bytes, datetime]] = {}
        self.on_put = on_put
        self.on_get = on_get
        self.on_delete = on_delete
        self.on_list = on_list

    def _check_deadline(self, deadline: float | None) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ObjectStorageUnavailableError("Skill storage deadline exceeded.")
        return remaining

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        sha256_hex: str | None = None,
        deadline: float | None = None,
    ) -> None:
        remaining = self._check_deadline(deadline)
        if sha256_hex is not None and hashlib.sha256(data).hexdigest() != sha256_hex:
            raise ObjectStorageUnavailableError("Checksum mismatch on put.")
        if self.on_put is not None:
            res = self.on_put(key, data)
            if asyncio.iscoroutine(res):
                try:
                    await asyncio.wait_for(res, timeout=remaining)
                except TimeoutError as exc:
                    raise ObjectStorageUnavailableError(
                        "Skill storage deadline exceeded."
                    ) from exc
        self.objects[key] = (bytes(data), datetime.now(UTC))

    async def get(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
        deadline: float | None = None,
    ) -> bytes:
        remaining = self._check_deadline(deadline)
        if self.on_get is not None:
            res = self.on_get(key)
            if asyncio.iscoroutine(res):
                try:
                    await asyncio.wait_for(res, timeout=remaining)
                except TimeoutError as exc:
                    raise ObjectStorageUnavailableError(
                        "Skill storage deadline exceeded."
                    ) from exc
        entry = self.objects.get(key)
        if entry is None:
            raise ObjectNotFoundError(f"Object not found: {key}")
        data = entry[0]
        if max_bytes is not None:
            return data[:max_bytes]
        return data

    async def delete_many(
        self, keys: Sequence[str], *, deadline: float | None = None
    ) -> list[str]:
        remaining = self._check_deadline(deadline)
        key_list = list(keys)
        if self.on_delete is not None:
            res = self.on_delete(key_list)
            if asyncio.iscoroutine(res):
                try:
                    await asyncio.wait_for(res, timeout=remaining)
                except TimeoutError as exc:
                    raise ObjectStorageUnavailableError(
                        "Skill storage deadline exceeded."
                    ) from exc
        for key in key_list:
            self.objects.pop(key, None)
        return []

    async def list(
        self, prefix: str, *, deadline: float | None = None
    ) -> list[ObjectInfo]:
        remaining = self._check_deadline(deadline)
        if self.on_list is not None:
            res = self.on_list(prefix)
            if asyncio.iscoroutine(res):
                try:
                    await asyncio.wait_for(res, timeout=remaining)
                except TimeoutError as exc:
                    raise ObjectStorageUnavailableError(
                        "Skill storage deadline exceeded."
                    ) from exc
        return [
            ObjectInfo(key=k, size_bytes=len(data), last_modified=ts)
            for k, (data, ts) in sorted(self.objects.items())
            if k.startswith(prefix)
        ]


def _classify_botocore_error(exc: Exception, *, operation: str) -> ObjectStorageError:
    """Classify a boto3/botocore exception into NotFound, Corrupt, Misconfigured, or Unavailable."""
    # Avoid top-level botocore imports so deployments without S3 never import it.
    from botocore.exceptions import (  # type: ignore[import-untyped]
        ClientError,
        CredentialRetrievalError,
        NoCredentialsError,
        PartialCredentialsError,
    )

    if isinstance(exc, (NoCredentialsError, PartialCredentialsError)):
        return ObjectStorageMisconfiguredError(
            f"Skill storage S3 {operation} failed: no AWS credentials found."
        )
    if isinstance(exc, CredentialRetrievalError):
        return ObjectStorageUnavailableError(
            f"Skill storage S3 {operation} failed: credential retrieval error."
        )
    if isinstance(exc, ClientError):
        response = getattr(exc, "response", None) or {}
        err = response.get("Error") or {}
        code = str(err.get("Code", ""))
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        op_name = str(getattr(exc, "operation_name", ""))

        # STS / web-identity credential fetch errors count as transient unavailability
        # (never misconfigured) so an STS blip does not crash-loop pods.
        if op_name in _STS_OPERATIONS or code in _STS_UNAVAILABLE_CODES:
            return ObjectStorageUnavailableError(
                f"Skill storage S3 {operation} failed during credential fetch ({code or op_name})."
            )

        # Per-object unreadable/corrupt states on get (archived object or broken KMS key):
        # skip only that skill rather than stalling the whole controller.
        # Throttling stays transient unavailability.
        if operation == "get" and (
            code == "InvalidObjectState"
            or (code.startswith("KMS") and "Throttling" not in code)
        ):
            return ObjectCorruptError(
                f"Skill storage S3 get failed due to unreadable object state ({code})."
            )

        # Misconfiguration codes (including NoSuchBucket, AccessDenied) are checked
        # BEFORE missing-key rules so a deleted bucket returns 503, not 404/skip.
        if code in _MISCONFIGURED_ERROR_CODES or status == 403:
            return ObjectStorageMisconfiguredError(
                f"Skill storage S3 {operation} refused ({code or status})."
            )

        if code in _NOT_FOUND_ERROR_CODES:
            return ObjectNotFoundError(f"S3 object not found ({code}).")

        return ObjectStorageUnavailableError(
            f"Skill storage S3 {operation} failed ({code or status or type(exc).__name__})."
        )
    return ObjectStorageUnavailableError(
        f"Skill storage S3 {operation} failed ({type(exc).__name__})."
    )


class S3ObjectClient:
    """S3-backed :class:`ObjectClient` running ``boto3`` on a dedicated thread pool.

    ``boto3`` and ``botocore`` are imported lazily inside ``__init__`` so that
    processes with no S3 bucket configured never load them.
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str | None = None,
        endpoint_url: str | None = None,
        addressing_style: Literal["auto", "path", "virtual"] = "auto",
        kms_key_id: str | None = None,
        max_workers: int = _S3_THREAD_POOL_WORKERS,
    ) -> None:
        import boto3  # type: ignore[import-untyped]
        from botocore.config import Config as BotoConfig  # type: ignore[import-untyped]

        self.bucket = bucket
        self.kms_key_id = kms_key_id
        boto_config = BotoConfig(
            connect_timeout=_S3_CONNECT_TIMEOUT_SECONDS,
            read_timeout=_S3_READ_TIMEOUT_SECONDS,
            retries={"max_attempts": _S3_MAX_ATTEMPTS, "mode": "standard"},
            max_pool_connections=max_workers,
            s3={"addressing_style": addressing_style},
        )
        session = boto3.Session()
        client_kwargs: dict[str, Any] = {"config": boto_config}
        if region:
            client_kwargs["region_name"] = region
        if endpoint_url:
            client_kwargs["endpoint_url"] = endpoint_url
        self._client: Any = session.client("s3", **client_kwargs)
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="skill-s3"
        )

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=False)

    async def _run(
        self,
        operation: str,
        fn: Callable[[], Any],
        *,
        deadline: float | None,
    ) -> Any:
        timeout: float | None = None
        if deadline is not None:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise ObjectStorageUnavailableError(
                    f"Skill storage S3 {operation} deadline exceeded."
                )
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._pool, fn)
        try:
            if timeout is not None:
                return await asyncio.wait_for(fut, timeout=timeout)
            return await fut
        except TimeoutError as exc:
            raise ObjectStorageUnavailableError(
                f"Skill storage S3 {operation} deadline exceeded."
            ) from exc
        except ObjectStorageError:
            raise
        except Exception as exc:
            raise _classify_botocore_error(exc, operation=operation) from exc

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        sha256_hex: str | None = None,
        deadline: float | None = None,
    ) -> None:
        digest_bytes = (
            bytes.fromhex(sha256_hex)
            if sha256_hex is not None
            else hashlib.sha256(data).digest()
        )
        checksum_b64 = base64.b64encode(digest_bytes).decode("ascii")

        def _do_put() -> None:
            kwargs: dict[str, Any] = {
                "Bucket": self.bucket,
                "Key": key,
                "Body": data,
                "ChecksumSHA256": checksum_b64,
            }
            if self.kms_key_id:
                kwargs["ServerSideEncryption"] = "aws:kms"
                kwargs["SSEKMSKeyId"] = self.kms_key_id
            self._client.put_object(**kwargs)

        await self._run("put", _do_put, deadline=deadline)

    async def get(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
        deadline: float | None = None,
    ) -> bytes:
        def _do_get() -> bytes:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
            body = response["Body"]
            try:
                if max_bytes is not None:
                    return bytes(body.read(max_bytes))
                return bytes(body.read())
            finally:
                body.close()

        result: bytes = await self._run("get", _do_get, deadline=deadline)
        return result

    async def delete_many(
        self, keys: Sequence[str], *, deadline: float | None = None
    ) -> list[str]:
        key_list = list(keys)
        if not key_list:
            return []

        def _do_delete() -> list[str]:
            failed: list[str] = []
            for start in range(0, len(key_list), _S3_DELETE_BATCH_SIZE):
                chunk = key_list[start : start + _S3_DELETE_BATCH_SIZE]
                response = self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True},
                )
                for err in response.get("Errors") or []:
                    if err.get("Code") not in _NOT_FOUND_ERROR_CODES:
                        key = err.get("Key")
                        if isinstance(key, str):
                            failed.append(key)
            return failed

        result: list[str] = await self._run("delete", _do_delete, deadline=deadline)
        return result

    async def list(
        self, prefix: str, *, deadline: float | None = None
    ) -> list[ObjectInfo]:
        def _do_list() -> list[ObjectInfo]:
            out: list[ObjectInfo] = []
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                for item in page.get("Contents") or []:
                    key = item.get("Key")
                    size = item.get("Size", 0)
                    last_mod = item.get("LastModified")
                    if isinstance(key, str):
                        out.append(
                            ObjectInfo(
                                key=key,
                                size_bytes=int(size),
                                last_modified=last_mod
                                if isinstance(last_mod, datetime)
                                else None,
                            )
                        )
            return out

        result: list[ObjectInfo] = await self._run("list", _do_list, deadline=deadline)
        return result
