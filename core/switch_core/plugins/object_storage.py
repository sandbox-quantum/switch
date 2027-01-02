"""The object store for the files of items Switch keeps (`item_files.py`).

Optional. With `PLUGIN_S3_BUCKET` set, a file of an item of kind `files` is
an object in that bucket, and its bytes never pass through Switch: Switch
signs a link to put it and a link to get it, each for one object and a short
time, and the browser or agent talks to the bucket. Unset, the bytes are kept
in the database and pass through Switch.

An object's key is `<prefix>/<workspace id>/items/<item id>/<random>`, so a
workspace's objects are one prefix, and a path a person chose is never part
of a key.

`boto3` is imported only when a bucket is set.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_PREFIX = re.compile(r"^[A-Za-z0-9._/-]+$")
_ITEM_ID = re.compile(r"^[0-9a-f-]{32,36}$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_DELETE_BATCH = 1000
_WORKERS = 8
_CONNECT_TIMEOUT_SECONDS = 2
_READ_TIMEOUT_SECONDS = 10
# The most S3 takes in one PUT.
SINGLE_PUT_MAX_BYTES = 5 * 1024**3


class ObjectStoreError(RuntimeError):
    """The object store could not be reached, or refused."""


@dataclass(frozen=True)
class ObjectStoreSettings:
    bucket: str | None
    prefix: str
    region: str | None
    endpoint_url: str | None
    allow_insecure_endpoint: bool
    addressing_style: Literal["auto", "path", "virtual"]
    kms_key_id: str | None

    def validate(self) -> None:
        if self.bucket is None:
            return
        if not _BUCKET.fullmatch(self.bucket) or ".." in self.bucket:
            raise ValueError(
                f"PLUGIN_S3_BUCKET ({self.bucket!r}) is not a valid S3 bucket name."
            )
        if self.prefix and (
            self.prefix.startswith("/")
            or "//" in self.prefix
            or not _PREFIX.fullmatch(self.prefix)
            or ".." in self.prefix.split("/")
        ):
            raise ValueError(
                "PLUGIN_S3_PREFIX holds letters, digits, '.', '_', '-' and '/', "
                "and no leading '/', '//' or '..'."
            )
        if self.endpoint_url is not None:
            parts = urlsplit(self.endpoint_url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError(
                    "PLUGIN_S3_ENDPOINT_URL must be an http:// or https:// URL."
                )
            if parts.scheme == "http" and not (
                self.allow_insecure_endpoint or _is_loopback(parts.hostname)
            ):
                raise ValueError(
                    "PLUGIN_S3_ENDPOINT_URL uses plain http:// on a host that is "
                    "not loopback; use https:// or set "
                    "PLUGIN_S3_ALLOW_INSECURE_ENDPOINT=true."
                )


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _canonical_tenant(tenant_id: str) -> str:
    try:
        parsed = uuid.UUID(tenant_id)
    except ValueError as error:
        raise ValueError(
            f"Workspace id {tenant_id!r} cannot be part of an object key."
        ) from error
    if str(parsed) != tenant_id.lower():
        raise ValueError(f"Workspace id {tenant_id!r} cannot be part of an object key.")
    return tenant_id


def workspace_prefix(prefix: str, tenant_id: str) -> str:
    """The prefix every plug-in object of workspace `tenant_id` is under."""
    base = f"{prefix.rstrip('/')}/" if prefix else ""
    return f"{base}{_canonical_tenant(tenant_id)}/"


def tenant_prefix(prefix: str, tenant_id: str) -> str:
    """The prefix every item-file object of workspace `tenant_id` is under."""
    return f"{workspace_prefix(prefix, tenant_id)}items/"


def new_object_key(prefix: str, tenant_id: str, item_id: str) -> str:
    if not _ITEM_ID.fullmatch(item_id):
        raise ValueError(f"Item id {item_id!r} cannot be part of an object key.")
    return f"{tenant_prefix(prefix, tenant_id)}{item_id}/{secrets.token_hex(16)}"


def new_package_source_key(prefix: str, tenant_id: str, slug: str) -> str:
    if not _SLUG.fullmatch(slug):
        raise ValueError(f"Plug-in slug {slug!r} cannot be part of an object key.")
    return (
        f"{workspace_prefix(prefix, tenant_id)}packages/{slug}/"
        f"{secrets.token_hex(16)}.zip"
    )


@dataclass(frozen=True)
class SignedUpload:
    """Where to PUT one object's bytes, and the headers the request must
    carry for its signature to hold."""

    url: str
    headers: dict[str, str]


class ObjectStore(Protocol):
    prefix: str

    async def sign_upload(
        self, key: str, *, size: int, content_type: str, seconds: int
    ) -> SignedUpload: ...

    async def sign_download(
        self, key: str, *, content_type: str, disposition: str, seconds: int
    ) -> str: ...

    async def size_of(self, key: str) -> int | None:
        """The object's size; None where there is no such object."""
        ...

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> None: ...

    async def get_bytes(self, key: str) -> bytes | None: ...

    async def delete_many(self, keys: list[str]) -> list[str]:
        """Delete `keys`; the ones that could not be deleted. A key naming no
        object counts as deleted."""
        ...

    async def keys_under(self, prefix: str) -> list[str]: ...


@dataclass
class InMemoryObjectStore:
    """An object store for tests: `objects` is what a client put."""

    prefix: str = ""
    objects: dict[str, bytes] = field(default_factory=dict)
    signed_uploads: list[dict[str, Any]] = field(default_factory=list)

    async def sign_upload(
        self, key: str, *, size: int, content_type: str, seconds: int
    ) -> SignedUpload:
        self.signed_uploads.append(
            {"key": key, "size": size, "content_type": content_type}
        )
        return SignedUpload(
            url=f"https://bucket.example.com/{key}?signed=put",
            headers={"Content-Type": content_type},
        )

    async def sign_download(
        self, key: str, *, content_type: str, disposition: str, seconds: int
    ) -> str:
        return (
            f"https://bucket.example.com/{key}?signed=get"
            f"&type={content_type}&disposition={disposition}"
        )

    async def size_of(self, key: str) -> int | None:
        data = self.objects.get(key)
        return None if data is None else len(data)

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> None:
        del content_type
        self.objects[key] = data

    async def get_bytes(self, key: str) -> bytes | None:
        return self.objects.get(key)

    async def delete_many(self, keys: list[str]) -> list[str]:
        for key in keys:
            self.objects.pop(key, None)
        return []

    async def keys_under(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))


class S3ObjectStore:
    """An S3 bucket, with `boto3` on a small thread pool."""

    def __init__(self, settings: ObjectStoreSettings) -> None:
        import boto3  # type: ignore[import-untyped]
        from botocore.config import Config  # type: ignore[import-untyped]

        assert settings.bucket is not None, "an S3 object store names a bucket"
        self.bucket = settings.bucket
        self.prefix = settings.prefix.rstrip("/")
        self._kms_key_id = settings.kms_key_id
        kwargs: dict[str, Any] = {
            "config": Config(
                # Signed links are SigV4: the only kind KMS-encrypted objects
                # and every region take.
                signature_version="s3v4",
                connect_timeout=_CONNECT_TIMEOUT_SECONDS,
                read_timeout=_READ_TIMEOUT_SECONDS,
                retries={"max_attempts": 2, "mode": "standard"},
                max_pool_connections=_WORKERS,
                s3={"addressing_style": settings.addressing_style},
            )
        }
        if settings.region:
            kwargs["region_name"] = settings.region
        if settings.endpoint_url:
            kwargs["endpoint_url"] = settings.endpoint_url
        self._client: Any = boto3.Session().client("s3", **kwargs)
        self._pool = ThreadPoolExecutor(
            max_workers=_WORKERS, thread_name_prefix="plugin-s3"
        )

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=False)

    async def _run(self, what: str, call: Callable[[], Any]) -> Any:
        try:
            return await asyncio.get_running_loop().run_in_executor(self._pool, call)
        except Exception as error:
            raise ObjectStoreError(
                f"The object store could not {what} ({type(error).__name__})."
            ) from error

    def _encryption(self) -> dict[str, str]:
        if not self._kms_key_id:
            return {}
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self._kms_key_id}

    async def sign_upload(
        self, key: str, *, size: int, content_type: str, seconds: int
    ) -> SignedUpload:
        # The size and type are part of what is signed: the bucket refuses a
        # body of any other length.
        params = {
            "Bucket": self.bucket,
            "Key": key,
            "ContentLength": size,
            "ContentType": content_type,
            **self._encryption(),
        }
        url: str = await self._run(
            "sign an upload",
            lambda: self._client.generate_presigned_url(
                "put_object", Params=params, ExpiresIn=seconds, HttpMethod="PUT"
            ),
        )
        headers = {"Content-Type": content_type}
        if self._kms_key_id:
            headers["x-amz-server-side-encryption"] = "aws:kms"
            headers["x-amz-server-side-encryption-aws-kms-key-id"] = self._kms_key_id
        return SignedUpload(url=url, headers=headers)

    async def sign_download(
        self, key: str, *, content_type: str, disposition: str, seconds: int
    ) -> str:
        params = {
            "Bucket": self.bucket,
            "Key": key,
            "ResponseContentType": content_type,
            "ResponseContentDisposition": disposition,
        }
        url: str = await self._run(
            "sign a download",
            lambda: self._client.generate_presigned_url(
                "get_object", Params=params, ExpiresIn=seconds, HttpMethod="GET"
            ),
        )
        return url

    async def size_of(self, key: str) -> int | None:
        from botocore.exceptions import ClientError  # type: ignore[import-untyped]

        def head() -> int | None:
            try:
                answer = self._client.head_object(Bucket=self.bucket, Key=key)
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") in (
                    "404",
                    "NoSuchKey",
                    "NotFound",
                ):
                    return None
                raise
            return int(answer["ContentLength"])

        size: int | None = await self._run("look at an object", head)
        return size

    async def put_bytes(self, key: str, data: bytes, *, content_type: str) -> None:
        def put() -> None:
            self._client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                **self._encryption(),
            )

        await self._run("store an object", put)

    async def get_bytes(self, key: str) -> bytes | None:
        from botocore.exceptions import ClientError  # type: ignore[import-untyped]

        def get() -> bytes | None:
            try:
                answer = self._client.get_object(Bucket=self.bucket, Key=key)
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") in (
                    "404",
                    "NoSuchKey",
                    "NotFound",
                ):
                    return None
                raise
            body = answer["Body"]
            try:
                raw: bytes = body.read()
                return raw
            finally:
                body.close()

        data: bytes | None = await self._run("read an object", get)
        return data

    async def delete_many(self, keys: list[str]) -> list[str]:
        def delete() -> list[str]:
            failed: list[str] = []
            for start in range(0, len(keys), _DELETE_BATCH):
                answer = self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={
                        "Objects": [
                            {"Key": key} for key in keys[start : start + _DELETE_BATCH]
                        ],
                        "Quiet": True,
                    },
                )
                failed.extend(
                    error["Key"]
                    for error in answer.get("Errors") or []
                    if error.get("Code") not in ("NoSuchKey", "NotFound")
                    and isinstance(error.get("Key"), str)
                )
            return failed

        if not keys:
            return []
        failed: list[str] = await self._run("delete objects", delete)
        return failed

    async def keys_under(self, prefix: str) -> list[str]:
        def listed() -> list[str]:
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
            return [
                item["Key"] for page in pages for item in page.get("Contents") or []
            ]

        keys: list[str] = await self._run("list objects", listed)
        return keys


def object_store_of(settings: ObjectStoreSettings) -> S3ObjectStore | None:
    """The object store `settings` name; None where they name no bucket."""
    settings.validate()
    return None if settings.bucket is None else S3ObjectStore(settings)


# The process's object store, for what runs outside a request with nothing
# injected: deleting a workspace's objects once the workspace is gone.
_active: ObjectStore | None = None


def set_active_object_store(store: ObjectStore | None) -> None:
    global _active
    _active = store


async def best_effort_delete_workspace_objects(tenant_id: str) -> None:
    """Delete every object kept for the files of workspace `tenant_id`'s
    items, once its rows are gone. What cannot be deleted is logged and left."""
    if _active is None:
        return
    try:
        keys = await _active.keys_under(workspace_prefix(_active.prefix, tenant_id))
        failed = await _active.delete_many(keys)
    except (ObjectStoreError, ValueError) as error:
        logger.warning(
            "The objects of workspace %s's items could not be deleted and are "
            "left in the object store: %s",
            tenant_id,
            error,
        )
        return
    if failed:
        logger.warning(
            "%d objects of workspace %s's items could not be deleted and are "
            "left in the object store",
            len(failed),
            tenant_id,
        )
