"""Tests for S3 skill blob storage (Step 2: Tests 3, 4, 7, 8, 11, 12)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace

import boto3
import pytest
from fastapi import HTTPException
from moto import mock_aws
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations.callctx import CallContext, call_context
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.skills import read_skill
from switch_core.db.models import (
    Skill,
    SkillBlob,
    Tenant,
    require_tenant_id,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_blob_store import (
    DefaultSkillBlobStore,
    SkillBlobStorageUnavailableError,
)
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.skills import (
    SkillCreateRequest,
    SkillUpdateRequest,
    attach_skill_to_agent,
    create_skill,
    get_skill,
    get_skill_store,
    list_skills,
    update_skill,
)
from switch_core.skill_object_client import (
    InMemoryObjectClient,
    ObjectCorruptError,
    ObjectNotFoundError,
    ObjectStorageMisconfiguredError,
    ObjectStorageUnavailableError,
    S3ObjectClient,
    _classify_botocore_error,
    build_skill_object_key,
    build_tenant_prefix,
    probe_object_client,
)
from switch_core.skill_storage import (
    SkillStorageSettings,
    reset_skill_blob_store,
    set_skill_blob_store,
)
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.agent_route_harness import add_user
from tests.switch_core.management.harness import (
    add_member,
    build_harness,
    create_managed_agent,
    definition,
    enroll_console,
    ensure_connected,
    provider,
    status_report,
)
from tests.switch_core.test_config_teams_app import _config

# ── Test 8: Settings validation ──────────────────────────────────────────────


def test_settings_validation() -> None:
    # Default database mode requires no bucket.
    SkillStorageSettings().validate()

    # s3 without a bucket is refused.
    with pytest.raises(ValueError, match="SKILL_S3_BUCKET is required"):
        SkillStorageSettings(storage="s3", bucket=None).validate()

    # Bad prefixes are refused.
    for bad_prefix in ("/leading", "a/../b", "a//b", "has space", "bad?char"):
        with pytest.raises(ValueError, match="SKILL_S3_PREFIX"):
            SkillStorageSettings(
                storage="s3", bucket="valid-bucket", prefix=bad_prefix
            ).validate()

    # Trailing slash is accepted and normalized.
    SkillStorageSettings(
        storage="s3", bucket="valid-bucket", prefix="env/prod/"
    ).validate()

    # Plain http:// off loopback is refused unless opted in.
    with pytest.raises(ValueError, match="SKILL_S3_ALLOW_INSECURE_ENDPOINT"):
        SkillStorageSettings(
            storage="s3",
            bucket="valid-bucket",
            endpoint_url="http://minio.internal:9000",
        ).validate()

    # Loopback http:// is allowed without opt-in; off-loopback http:// allowed with opt-in.
    SkillStorageSettings(
        storage="s3",
        bucket="valid-bucket",
        endpoint_url="http://127.0.0.1:9000",
    ).validate()
    SkillStorageSettings(
        storage="s3",
        bucket="valid-bucket",
        endpoint_url="http://localhost:9000",
    ).validate()
    SkillStorageSettings(
        storage="s3",
        bucket="valid-bucket",
        endpoint_url="http://minio.internal:9000",
        allow_insecure_endpoint=True,
    ).validate()

    # SwitchConfig enforces the same validation, addressing style, and MinIO http endpoint.
    with pytest.raises(ValidationError, match="SKILL_S3_BUCKET is required"):
        _config(skill_storage="s3", skill_s3_bucket="")

    with pytest.raises(ValidationError):
        _config(
            skill_storage="s3",
            skill_s3_bucket="valid-bucket",
            skill_s3_addressing_style="bogus",
        )

    with pytest.raises(ValidationError, match="SKILL_S3_ALLOW_INSECURE_ENDPOINT"):
        _config(
            skill_storage="s3",
            skill_s3_bucket="switch-skills",
            skill_s3_endpoint_url="http://minio:9000",
        )

    minio_cfg = _config(
        skill_storage="s3",
        skill_s3_bucket="switch-skills",
        skill_s3_endpoint_url="http://minio:9000",
        skill_s3_addressing_style="path",
        skill_s3_allow_insecure_endpoint=True,
    )
    assert minio_cfg.skill_storage_settings.addressing_style == "path"
    assert minio_cfg.skill_storage_settings.endpoint_url == "http://minio:9000"


# ── Test 7: Key builder & boto3 S3ObjectClient against moto ──────────────────


def test_key_builder_shapes_and_guards() -> None:
    tid = str(uuid.uuid4())
    digest = "a" * 64
    assert build_skill_object_key("", tid, digest) == f"{tid}/{digest}"
    assert build_skill_object_key("env/dev/", tid, digest) == f"env/dev/{tid}/{digest}"
    assert build_tenant_prefix("", tid) == f"{tid}/"
    assert build_tenant_prefix("env/dev/", tid) == f"env/dev/{tid}/"

    with pytest.raises(ValueError):
        build_skill_object_key("", "not-a-uuid", digest)
    with pytest.raises(ValueError):
        build_skill_object_key("", tid, "not-a-sha256")
    with pytest.raises(ValueError):
        build_skill_object_key("", tid, "A" * 64)


async def test_s3_object_client_against_moto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    with mock_aws():
        raw_s3 = boto3.client("s3", region_name="us-east-1")
        raw_s3.create_bucket(Bucket="skills-test-bucket")

        client = S3ObjectClient(bucket="skills-test-bucket", region="us-east-1")
        try:
            tid_a = str(uuid.uuid4())
            tid_b = str(uuid.uuid4())
            payload = b"hello skill world"
            digest = hashlib.sha256(payload).hexdigest()
            key_a = build_skill_object_key("prod/", tid_a, digest)
            key_b = build_skill_object_key("prod/", tid_b, digest)

            await client.put(key_a, payload, sha256_hex=digest)
            await client.put(key_b, payload, sha256_hex=digest)

            # Round trip.
            assert await client.get(key_a, max_bytes=len(payload) + 1) == payload

            # Read capped at max_bytes (does not trust ContentLength).
            assert await client.get(key_a, max_bytes=5) == b"hello"

            # 404 maps to ObjectNotFoundError.
            with pytest.raises(ObjectNotFoundError):
                await client.get(build_skill_object_key("prod/", tid_a, "b" * 64))

            # Prefix listing with trailing slash isolates workspaces.
            listed = await client.list(build_tenant_prefix("prod/", tid_a))
            assert [info.key for info in listed] == [key_a]

            # Probe succeeds and cleans up its probe object.
            await probe_object_client(client, prefix="prod/")
            probe_leftovers = await client.list("prod/.probe/")
            assert probe_leftovers == []

            # Delete removes key_a and leaves key_b.
            assert await client.delete_many([key_a]) == []
            with pytest.raises(ObjectNotFoundError):
                await client.get(key_a)
            assert await client.get(key_b) == payload
        finally:
            client.close()

        # Missing bucket is classified as misconfigured (refuses startup).
        bad_client = S3ObjectClient(bucket="no-such-bucket-xyz", region="us-east-1")
        try:
            with pytest.raises(ObjectStorageMisconfiguredError):
                await probe_object_client(bad_client, prefix="prod/")
        finally:
            bad_client.close()


# ── Error classification table test & probe edge cases ───────────────────────


@pytest.mark.parametrize(
    ("operation", "make_exc", "expected_cls", "not_cls"),
    [
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "NoSuchBucket"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "GetObject",
            ),
            ObjectStorageMisconfiguredError,
            ObjectNotFoundError,
        ),
        (
            "put",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "NoSuchBucket"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "PutObject",
            ),
            ObjectStorageMisconfiguredError,
            ObjectNotFoundError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "NoSuchKey"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "GetObject",
            ),
            ObjectNotFoundError,
            ObjectStorageMisconfiguredError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "InvalidObjectState"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                "GetObject",
            ),
            ObjectCorruptError,
            ObjectStorageUnavailableError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "KMS.DisabledException"},
                    "ResponseMetadata": {"HTTPStatusCode": 400},
                },
                "GetObject",
            ),
            ObjectCorruptError,
            ObjectStorageUnavailableError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "KMS.ThrottlingException"},
                    "ResponseMetadata": {"HTTPStatusCode": 429},
                },
                "GetObject",
            ),
            ObjectStorageUnavailableError,
            ObjectCorruptError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "AccessDenied"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                "GetObject",
            ),
            ObjectStorageMisconfiguredError,
            ObjectCorruptError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["NoCredentialsError"]
            ).NoCredentialsError(),
            ObjectStorageMisconfiguredError,
            ObjectNotFoundError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["CredentialRetrievalError"]
            ).CredentialRetrievalError(provider="imds", error_msg="timeout"),
            ObjectStorageUnavailableError,
            ObjectStorageMisconfiguredError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["EndpointConnectionError"]
            ).EndpointConnectionError(endpoint_url="https://s3.example"),
            ObjectStorageUnavailableError,
            ObjectStorageMisconfiguredError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "AccessDenied"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                "AssumeRoleWithWebIdentity",
            ),
            ObjectStorageUnavailableError,
            ObjectStorageMisconfiguredError,
        ),
        (
            "get",
            lambda: __import__(
                "botocore.exceptions", fromlist=["ClientError"]
            ).ClientError(
                {
                    "Error": {"Code": "InvalidIdentityToken"},
                    "ResponseMetadata": {"HTTPStatusCode": 400},
                },
                "AssumeRoleWithWebIdentity",
            ),
            ObjectStorageUnavailableError,
            ObjectStorageMisconfiguredError,
        ),
    ],
)
def test_classify_botocore_error_table(
    operation: str,
    make_exc: Callable[[], Exception],
    expected_cls: type[Exception],
    not_cls: type[Exception],
) -> None:
    classified = _classify_botocore_error(make_exc(), operation=operation)
    assert isinstance(classified, expected_cls)
    assert not isinstance(classified, not_cls)


async def test_probe_readback_not_found_is_misconfigured_and_respects_deadline() -> (
    None
):
    def _drop_on_get(key: str) -> None:
        raise ObjectNotFoundError(f"missing {key}")

    mem_missing = InMemoryObjectClient(on_get=_drop_on_get)
    with pytest.raises(ObjectStorageMisconfiguredError, match="NotFound"):
        await probe_object_client(mem_missing, prefix="p")

    blocker = asyncio.Event()

    async def _hang_put(_key: str, _data: bytes) -> None:
        await blocker.wait()

    mem_slow = InMemoryObjectClient(on_put=_hang_put)
    with pytest.raises(ObjectStorageUnavailableError, match="deadline"):
        await probe_object_client(mem_slow, prefix="p", timeout_seconds=0.05)
    blocker.set()


# ── Test 4: Tenancy & cache isolation ────────────────────────────────────────


async def test_tenancy_cache_isolation_makes_no_s3_call_for_other_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    get_calls: list[str] = []
    mem = InMemoryObjectClient(on_get=lambda key: get_calls.append(key))
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="iso",
        cache_max_bytes=1024 * 1024,
    )

    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    async with session_factory() as session:
        session.add_all(
            [
                Tenant(id=tenant_a, name="ws-a", slug=f"ws-a-{tenant_a[:8]}"),
                Tenant(id=tenant_b, name="ws-b", slug=f"ws-b-{tenant_b[:8]}"),
            ]
        )
        await session.commit()

    payload = b"secret workspace A skill bytes"
    with tenant_scope(tenant_a):
        async with session_factory() as session:
            digest, _ = await store.put_blob(session, payload)
            await session.commit()
        # Warm the cache for tenant A.
        async with session_factory() as session:
            assert await store.get_blob(session, digest) == payload
            assert len(get_calls) == 1

    # Workspace B asks for A's digest: gets nothing and makes NO S3 call.
    get_calls.clear()
    with tenant_scope(tenant_b):
        async with session_factory() as session:
            assert await store.get_blob(session, digest) is None
            assert await store.get_blobs(session, [digest]) == {}
            assert get_calls == []


# ── Test 3: Unavailable is not missing; corrupt not cached; ETag rule ────────


async def test_unavailable_missing_corrupt_and_assignment_etag(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fail_gets = False

    def _on_get(_key: str) -> None:
        if fail_gets:
            raise ObjectStorageUnavailableError("S3 503 simulated")

    mem = InMemoryObjectClient(on_get=_on_get)
    blob_store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="test3",
        cache_max_bytes=1024 * 1024,
    )
    set_skill_blob_store(blob_store)
    try:
        harness = build_harness(session_factory, skills=True)
        alice = await add_member(harness.session_factory, "s3-alice")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, alice)
            await ensure_connected(client, controller)
            report = status_report(1, providers=[provider("claude")])
            report["controller"]["features"].append("skills.isolated")
            st = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            assert st.status_code == 200, st.text
            created = await create_managed_agent(
                client,
                alice,
                name="s3-bot",
                controller_id=controller.controller_id,
                definition_body=definition(),
            )
            assert created.status_code == 201, created.text
            agent_id = created.json()["agent_id"]

            async with session_factory() as session:
                skill_ok = await create_skill(
                    SkillCreateRequest(
                        slug="skill-ok",
                        description="Healthy skill.",
                        content="# OK\nWorks.\n",
                    ),
                    alice,
                    session,
                    get_skill_store(),
                )
                skill_bad = await create_skill(
                    SkillCreateRequest(
                        slug="skill-bad",
                        description="Will go missing.",
                        content="# Bad\nMissing soon.\n",
                    ),
                    alice,
                    session,
                    get_skill_store(),
                )
                agent_store = AgentStore()
                await attach_skill_to_agent(
                    agent_id,
                    skill_ok.id,
                    alice,
                    session,
                    agent_store,
                    get_skill_store(),
                )
                await attach_skill_to_agent(
                    agent_id,
                    skill_bad.id,
                    alice,
                    session,
                    agent_store,
                    get_skill_store(),
                )
                await session.commit()

            assignment_url = (
                f"/v1/management/controllers/{controller.controller_id}/assignment"
            )

            # 1) S3 unavailable (cold cache): assignment raises (503 in app),
            #    GET /skills/{id} -> 503, GET /skills returns the list without warnings.
            set_skill_blob_store(
                DefaultSkillBlobStore(
                    write_mode="s3",
                    object_client=mem,
                    key_prefix="test3",
                    cache_max_bytes=1024 * 1024,
                )
            )
            fail_gets = True
            with pytest.raises(SkillBlobStorageUnavailableError):
                await client.get(assignment_url, headers=controller.headers)

            async with session_factory() as session:
                with pytest.raises(HTTPException) as exc_info:
                    await get_skill(skill_ok.id, alice, session, get_skill_store())
                assert exc_info.value.status_code == 503

                summaries = await list_skills(
                    alice, session, get_skill_store(), scope="mine"
                )
                assert {s.slug for s in summaries} == {"skill-ok", "skill-bad"}
                assert all(s.delivery_warning is None for s in summaries)

            # 2) Object missing (404): skill_bad is skipped, skill_ok is delivered,
            #    assignment has NO ETag and returns 200 even with matching If-None-Match.
            fail_gets = False
            resp_initial = await client.get(assignment_url, headers=controller.headers)
            assert resp_initial.status_code == 200
            good_etag = resp_initial.headers["etag"]
            assert good_etag

            # Install a fresh store (empty cache) on the same mem client, then remove skill_bad.
            set_skill_blob_store(
                DefaultSkillBlobStore(
                    write_mode="s3",
                    object_client=mem,
                    key_prefix="test3",
                    cache_max_bytes=1024 * 1024,
                )
            )
            bad_key = next(
                k for k, (v, _) in mem.objects.items() if b"Missing soon." in v
            )
            saved_bad_bytes = mem.objects.pop(bad_key)[0]

            resp_missing = await client.get(
                assignment_url,
                headers={**controller.headers, "If-None-Match": good_etag},
            )
            assert resp_missing.status_code == 200
            assert "etag" not in {k.lower() for k in resp_missing.headers}
            delivered = [
                s["name"]
                for s in resp_missing.json()["agents"][0]["definition"].get(
                    "skills", []
                )
            ]
            assert delivered == ["skill-ok"]

            # Gateway detail & edit return 409 (skill_files_missing) instead of 500.
            async with session_factory() as session:
                with pytest.raises(HTTPException) as detail_exc:
                    await get_skill(skill_bad.id, alice, session, get_skill_store())
                assert detail_exc.value.status_code == 409
                assert isinstance(detail_exc.value.detail, dict)
                assert detail_exc.value.detail["code"] == "skill_files_missing"
                assert (
                    "switch-skill-storage verify" in detail_exc.value.detail["message"]
                )

                with pytest.raises(HTTPException) as edit_exc:
                    await update_skill(
                        skill_bad.id,
                        SkillUpdateRequest(description="Updated"),
                        alice,
                        session,
                        get_skill_store(),
                    )
                assert edit_exc.value.status_code == 409
                assert isinstance(edit_exc.value.detail, dict)
                assert edit_exc.value.detail["code"] == "skill_files_missing"

            # read_skill reports missing files clearly instead of "not attached",
            # while still serving healthy skills and reporting genuinely unattached ones.
            init_operations_protocol(
                SimpleNamespace(  # type: ignore[arg-type]
                    session_factory=session_factory,
                    config=SimpleNamespace(feature_flags={"skills": True}),
                    agent_store=AgentStore(),
                )
            )
            with call_context(
                CallContext(agent_id=agent_id, session_key=None, session=None)
            ):
                ok_res = await read_skill("skill-ok")
                assert "Works." in ok_res["content"]
                with pytest.raises(
                    RuntimeError,
                    match="unavailable in storage.*switch-skill-storage verify",
                ):
                    await read_skill("skill-bad")
                with pytest.raises(ValueError, match="not attached to this agent"):
                    await read_skill("never-attached")

            # 3) Corrupt object (wrong hash): not delivered, NOT cached, no ETag.
            mem.objects[bad_key] = (b"X" * len(saved_bad_bytes), datetime.now(UTC))
            resp_corrupt = await client.get(
                assignment_url,
                headers={**controller.headers, "If-None-Match": good_etag},
            )
            assert resp_corrupt.status_code == 200
            assert "etag" not in {k.lower() for k in resp_corrupt.headers}
            delivered_corrupt = [
                s["name"]
                for s in resp_corrupt.json()["agents"][0]["definition"].get(
                    "skills", []
                )
            ]
            assert delivered_corrupt == ["skill-ok"]

            # Put the real bytes back: since corrupt bytes were NOT cached,
            # both skills and the ETag immediately return, and If-None-Match gives 304.
            mem.objects[bad_key] = (saved_bad_bytes, datetime.now(UTC))
            resp_healed = await client.get(assignment_url, headers=controller.headers)
            assert resp_healed.status_code == 200
            assert resp_healed.headers.get("etag") == good_etag
            delivered_healed = {
                s["name"]
                for s in resp_healed.json()["agents"][0]["definition"].get("skills", [])
            }
            assert delivered_healed == {"skill-ok", "skill-bad"}

            resp_304 = await client.get(
                assignment_url,
                headers={**controller.headers, "If-None-Match": good_etag},
            )
            assert resp_304.status_code == 304
    finally:
        reset_skill_blob_store()


# ── Test 11: Per-transaction deadline & concurrent puts ──────────────────────


async def test_put_blobs_deadline_and_concurrent_puts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    in_flight = 0
    max_in_flight = 0
    release = asyncio.Event()

    async def _blocking_put(_key: str, _data: bytes) -> None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await release.wait()
        finally:
            in_flight -= 1

    mem = InMemoryObjectClient(on_put=_blocking_put)
    blob_store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="deadline",
        tx_deadline_seconds=0.15,
    )
    skill_store = SkillStore(blob_store=blob_store)

    async with session_factory() as session:
        alice = await add_user(session, name="deadline-alice")
        await session.commit()

        before_blobs = (
            await session.execute(select(func.count()).select_from(SkillBlob))
        ).scalar_one()

        extra_files = {f"notes/f{i:02d}.md": f"file {i} content" for i in range(20)}
        skill = Skill(
            tenant_id=require_tenant_id(),
            slug="deadline-skill",
            title="Deadline Skill",
            description="21 files",
            owner_id=alice.id,
        )
        with pytest.raises(SkillBlobStorageUnavailableError, match="deadline"):
            await skill_store.create_with_files(
                session, skill, content="# Main\n", files=extra_files
            )
        await session.rollback()
        release.set()

        after_blobs = (
            await session.execute(select(func.count()).select_from(SkillBlob))
        ).scalar_one()
        assert after_blobs == before_blobs
        assert max_in_flight > 1


# ── Test 12: S3 off does not import boto3 ────────────────────────────────────


def test_s3_off_does_not_import_boto3() -> None:
    code = (
        "import sys\n"
        "from switch_core.config import SwitchConfig\n"
        "from switch_core.skill_storage import configure_skill_storage\n"
        "cfg = SwitchConfig(\n"
        "    db_host='db', db_port='5432', db_user='postgres', db_password='pw',\n"
        "    db_name='switch', id_server_name='switch.local',\n"
        "    agent_registration_token='token', secret_keys='test:' + 'x' * 40,\n"
        "    gateway_admin_email='admin@example.com', gateway_admin_password='pw',\n"
        ")\n"
        "configure_skill_storage(cfg)\n"
        "assert 'boto3' not in sys.modules, 'boto3 was imported!'\n"
        "assert 'botocore' not in sys.modules, 'botocore was imported!'\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SKILL_STORAGE", "SKILL_S3_"))
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


async def test_resave_repairs_missing_s3_object_even_with_warm_cache(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Re-saving identical bytes repairs a missing S3 object even when the
    in-process cache is warm (no cache shortcut and no HEAD)."""
    mem = InMemoryObjectClient()
    store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="repair",
        cache_max_bytes=1024 * 1024,
    )
    tid = require_tenant_id()
    payload = b"# Repairable\nExact bytes to restore in S3.\n"

    # 1) Save and commit.
    async with session_factory() as session:
        digest, _ = await store.put_blob(session, payload)
        await session.commit()

    key = build_skill_object_key("repair", tid, digest)
    assert key in mem.objects

    # 2) Warm the in-process cache via get_blob.
    async with session_factory() as session:
        assert await store.get_blob(session, digest) == payload

    # 3) Remove the object from S3 while the cache is still warm.
    mem.objects.pop(key)
    assert key not in mem.objects

    # 4) Re-save the same bytes and commit: must re-PUT to S3 despite warm cache.
    async with session_factory() as session:
        digest2, _ = await store.put_blob(session, payload)
        await session.commit()
    assert digest2 == digest
    assert key in mem.objects
    assert mem.objects[key][0] == payload

    # 5) Verify a fresh cold-cache store reads the restored bytes from S3.
    cold_store = DefaultSkillBlobStore(
        write_mode="s3",
        object_client=mem,
        key_prefix="repair",
        cache_max_bytes=0,
    )
    async with session_factory() as session:
        assert await cold_store.get_blob(session, digest) == payload


async def test_probe_object_client_fails_when_delete_denied_or_returns_failed() -> None:
    """`probe_object_client` must fail when `s3:DeleteObject` raises or returns
    item-level failed keys, and must only call `delete_many` once on success."""

    class _ReturnFailedDeleteClient(InMemoryObjectClient):
        async def delete_many(
            self, keys: Sequence[str], *, deadline: float | None = None
        ) -> list[str]:
            del deadline
            return list(keys)

    class _RaisingDeleteClient(InMemoryObjectClient):
        async def delete_many(
            self, keys: Sequence[str], *, deadline: float | None = None
        ) -> list[str]:
            del keys, deadline
            raise ObjectStorageMisconfiguredError("AccessDenied on DeleteObjects")

    with pytest.raises(ObjectStorageMisconfiguredError, match="s3:DeleteObject"):
        await probe_object_client(_ReturnFailedDeleteClient(), "probe-prefix")

    with pytest.raises(ObjectStorageMisconfiguredError, match="AccessDenied"):
        await probe_object_client(_RaisingDeleteClient(), "probe-prefix")

    delete_calls = 0

    def _count_delete(_keys: list[str]) -> None:
        nonlocal delete_calls
        delete_calls += 1

    ok_client = InMemoryObjectClient(on_delete=_count_delete)
    await probe_object_client(ok_client, "probe-prefix")
    assert delete_calls == 1
    assert ok_client.objects == {}
