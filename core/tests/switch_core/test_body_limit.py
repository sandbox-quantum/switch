"""The request body cap: refused on its declared length before any layer reads
it, cut off when it streams past the cap, and no change for a body within it.
The agent upload route caps its files per post and reads each file in chunks
that stop at the per-file limit."""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from starlette.datastructures import UploadFile

from switch_core.body_limit import BodyLimit, PartTooLarge, read_part
from switch_core.bridges.agent.api import handlers
from switch_core.bridges.agent.app import create_agent_bridge_app, log_http_exceptions
from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
from switch_core.config import (
    UPLOAD_FORM_OVERHEAD_BYTES,
    SwitchConfig,
    deprecated_env_names,
)
from switch_core.keys import Keyring
from switch_core.skill_limits import DEFAULT_SKILL_LIMITS
from switch_core.skill_storage import SkillStorageSettings
from switch_core.trust.client import NullTrustClient
from tests.db_buffer import QuietRooms

REQUEST_CAP = 1024
UPLOAD_CAP = 8 * 1024


def _echo_app() -> FastAPI:
    app = FastAPI()
    app.state.reads = 0

    @app.post("/agents/a1/message")
    async def message(request: Request) -> dict[str, int]:
        app.state.reads += 1
        return {"size": len(await request.body())}

    @app.post("/agents/a1/rooms/r1/media")
    async def media(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    @app.post("/v1/management/controllers/c1/status")
    async def status(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    return app


def _client(app: Any) -> httpx.AsyncClient:
    guarded = BodyLimit(app, request_max_bytes=REQUEST_CAP, upload_max_bytes=UPLOAD_CAP)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=guarded), base_url="http://test"
    )


async def test_a_declared_length_over_the_cap_never_reaches_the_app() -> None:
    app = _echo_app()
    async with _client(app) as client:
        response = await client.post("/agents/a1/message", content=b"x" * 1025)
    assert response.status_code == 413
    assert "1024-byte limit" in response.json()["detail"]
    assert app.state.reads == 0


async def test_a_controller_route_is_refused_in_the_management_envelope() -> None:
    async with _client(_echo_app()) as client:
        response = await client.post(
            "/v1/management/controllers/c1/status", content=b"x" * 2048
        )
    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["retryable"] is False


async def test_a_streamed_body_is_cut_off_at_the_cap() -> None:
    sent: list[int] = []

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(100):
            sent.append(1)
            yield b"x" * 256

    async with _client(_echo_app()) as client:
        response = await client.post("/agents/a1/message", content=chunks())
    assert response.status_code == 413
    assert "1024-byte limit" in response.json()["detail"]
    # Five chunks pass 1024 bytes; nothing after the fifth is asked for.
    assert len(sent) == 5


async def test_bodies_within_the_cap_reach_the_handler_whole() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"x" * 256

    async with _client(_echo_app()) as client:
        declared = await client.post("/agents/a1/message", content=b"x" * 1024)
        streamed = await client.post("/agents/a1/message", content=chunks())
    assert declared.json() == {"size": 1024}
    assert streamed.json() == {"size": 1024}


async def test_the_upload_route_takes_the_upload_cap() -> None:
    async with _client(_echo_app()) as client:
        upload = await client.post("/agents/a1/rooms/r1/media", content=b"x" * 4096)
        over = await client.post("/agents/a1/rooms/r1/media", content=b"x" * 8193)
        elsewhere = await client.post("/agents/a1/message", content=b"x" * 4096)
    assert upload.json() == {"size": 4096}
    assert over.status_code == 413
    assert elsewhere.status_code == 413


async def test_the_plugin_relay_takes_its_own_cap() -> None:
    app = _echo_app()

    @app.post("/plugins/v1/stores/p1/items/d/versions")
    async def relayed(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    guarded = BodyLimit(
        app,
        request_max_bytes=REQUEST_CAP,
        upload_max_bytes=UPLOAD_CAP,
        plugin_relay_max_bytes=16 * 1024,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=guarded), base_url="http://test"
    ) as client:
        within = await client.post(
            "/plugins/v1/stores/p1/items/d/versions", content=b"x" * 12 * 1024
        )
        over = await client.post(
            "/plugins/v1/stores/p1/items/d/versions", content=b"x" * (16 * 1024 + 1)
        )
    assert within.json() == {"size": 12 * 1024}
    assert over.status_code == 413


async def test_a_kept_store_and_a_package_upload_take_the_relays_cap() -> None:
    app = _echo_app()
    gateway = FastAPI()

    @app.post("/plugins/v1/kept/p1/items/d/versions")
    async def kept(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    @app.post("/plugins/v1/packages")
    async def published(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    @gateway.post("/plugins/packages")
    @gateway.post("/plugins/other")
    async def package(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    app.mount("/gateway", gateway)
    guarded = BodyLimit(
        app,
        request_max_bytes=REQUEST_CAP,
        upload_max_bytes=UPLOAD_CAP,
        plugin_relay_max_bytes=16 * 1024,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=guarded), base_url="http://test"
    ) as client:
        for path in (
            "/plugins/v1/kept/p1/items/d/versions",
            "/plugins/v1/packages",
            "/gateway/plugins/packages",
        ):
            within = await client.post(path, content=b"x" * 12 * 1024)
            over = await client.post(path, content=b"x" * (128 * 1024))
            assert within.json() == {"size": 12 * 1024}, path
            assert over.status_code == 413, path
        # No other gateway route is given the room.
        elsewhere = await client.post(
            "/gateway/plugins/other", content=b"x" * 12 * 1024
        )
    assert elsewhere.status_code == 413


async def test_a_body_streamed_to_a_mounted_app_is_cut_off_at_the_cap() -> None:
    app = FastAPI()
    gateway = FastAPI()

    @gateway.post("/rooms/import")
    async def import_rooms(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    app.mount("/gateway", gateway)

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(8):
            yield b"x" * 512

    async with _client(app) as client:
        response = await client.post("/gateway/rooms/import", content=chunks())
    assert response.status_code == 413


_BASE_SETTINGS = dict(
    db_host="db",
    db_port="5432",
    db_user="postgres",
    db_name="switch",
    id_server_name="switch.local",
    agent_registration_token="token",
    secret_keys="test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    gateway_admin_email="admin@example.com",
    db_password="placeholder",  # gitleaks:allow
    gateway_admin_password="placeholder",  # gitleaks:allow
)


def test_the_upload_cap_is_the_most_one_post_may_carry() -> None:
    mib = 1024 * 1024
    by_post = SwitchConfig(**_BASE_SETTINGS, media_max_bytes_per_post=64 * mib)  # type: ignore[arg-type]
    by_files = SwitchConfig(  # type: ignore[arg-type]
        **_BASE_SETTINGS, agent_media_max_files=2, agent_media_max_bytes=10 * mib
    )
    assert by_post.upload_max_bytes == 64 * mib + UPLOAD_FORM_OVERHEAD_BYTES
    assert by_files.upload_max_bytes == 20 * mib + UPLOAD_FORM_OVERHEAD_BYTES


def test_the_old_request_cap_name_is_still_read_with_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REQUEST_BODY_MAX_BYTES", "2048")
    monkeypatch.setenv("ATTACHMENT_UPLOAD_MAX_BYTES", "4096")
    monkeypatch.delenv("REQUEST_MAX_BYTES", raising=False)
    assert SwitchConfig(**_BASE_SETTINGS).request_max_bytes == 2048  # type: ignore[arg-type]
    warnings = " ".join(deprecated_env_names())
    assert "set REQUEST_MAX_BYTES instead" in warnings
    assert "ATTACHMENT_UPLOAD_MAX_BYTES is no longer read" in warnings


class _Config:
    agent_auth_cache_ttl_seconds = 1
    agent_auth_cache_max_entries = 16
    agent_open_limit = 8
    request_max_bytes = REQUEST_CAP
    upload_max_bytes = UPLOAD_CAP
    plugin_relay_max_bytes = 50 * 1024 * 1024
    skill_limits = DEFAULT_SKILL_LIMITS
    skill_piece_digest_cache_entries = 20_000
    skill_storage_settings = SkillStorageSettings()
    feature_flags: dict[str, bool] = {}
    keyring = Keyring.parse("test:" + "x" * 40, legacy_secret=None)
    oauth_issuer_url = None
    oauth_audience = None
    oauth_verify_issuer = True
    id_server_name = "test"
    service_connections_enabled = False
    db_pool_size = 30
    db_max_overflow = 10
    agent_pool_share = 0.5
    agent_requests_per_caller = 4
    agent_unknown_token_lookups = 4
    agent_open_caller_share = 0.5
    quota_agents_per_user = 100
    quota_agents_per_workspace = 500
    quota_subagents_per_agent = 100
    quota_rooms_per_workspace = 5000
    quota_rooms_per_user_per_hour = 100
    quota_api_keys_per_user = 50
    quota_controllers_per_user = 20
    quota_enrollment_codes_per_user = 10


def _bridge_app() -> FastAPI:
    """The real app with stores that fail if anything touches them, so a 413
    shows the cap answered before the refusal breaker or the bearer check."""
    app, _ = create_agent_bridge_app(
        agent_store=object(),  # type: ignore[arg-type]
        agent_session_store=object(),  # type: ignore[arg-type]
        room_store=object(),  # type: ignore[arg-type]
        room_service=object(),  # type: ignore[arg-type]
        client_lifecycle=object(),  # type: ignore[arg-type]
        collab_lifecycle=object(),  # type: ignore[arg-type]
        event_buffer=EventBuffer(
            object(), sequence_base=0, rooms=QuietRooms(), session_slots=None
        ),  # type: ignore[arg-type]
        resource_service=object(),  # type: ignore[arg-type]
        api_key_store=object(),  # type: ignore[arg-type]
        external_user_store=object(),  # type: ignore[arg-type]
        bridge_store=object(),  # type: ignore[arg-type]
        session_factory=object(),
        config=_Config(),  # type: ignore[arg-type]
        approval_outcomes=object(),  # type: ignore[arg-type]
        controller_auth=None,
        trust_client=NullTrustClient(),
        gateway_ui=None,
    )
    return app


async def test_the_cap_answers_before_the_breaker_and_the_bearer_check() -> None:
    transport = httpx.ASGITransport(app=_bridge_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        exchange = await client.post(
            "/v1/management/controllers/c1/token", content=b"x" * 2048
        )
        with_key = await client.post(
            "/agents/a1/message",
            content=b"x" * 2048,
            headers={"Authorization": "Bearer not-a-key"},
        )
    assert exchange.status_code == 413
    assert exchange.json()["error"]["code"] == "validation_error"
    assert with_key.status_code == 413


class _Protocol:
    def __init__(
        self, *, max_files: int, max_bytes: int, max_post_bytes: int = 1 << 30
    ) -> None:
        self.config = SimpleNamespace(
            agent_media_max_files=max_files,
            agent_media_max_bytes=max_bytes,
            media_max_bytes_per_post=max_post_bytes,
        )

        async def _refresh(_agent_id: str) -> None:
            return None

        self.connections = SimpleNamespace(
            live_in_room=lambda _a, _r: True,
            refresh=_refresh,
        )
        self.sent: list[list[tuple[bytes, str, str]]] = []

    async def send_media(
        self,
        agent_id: str,
        room_id: str,
        files: list[tuple[bytes, str, str]],
        *,
        caption: str | None,
        thread_id: str | None,
        extra_content: dict[str, object] | None = None,
    ) -> dict[str, object]:
        self.sent.append(files)
        return {"event_id": "$e1"}


async def _upload(protocol: _Protocol, files: list[bytes]) -> httpx.Response:
    app = FastAPI()
    app.add_exception_handler(HTTPException, log_http_exceptions)  # type: ignore[arg-type]
    app.include_router(handlers.router, prefix="/agents")
    app.dependency_overrides[handlers.get_agent_from_scope] = lambda: SimpleNamespace(
        id="a1"
    )
    app.dependency_overrides[handlers.get_protocol] = lambda: protocol
    parts = [
        ("files", (f"f{i}.bin", data, "application/octet-stream"))
        for i, data in enumerate(files)
    ]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/agents/a1/rooms/r1/media", files=parts)


async def test_a_post_of_more_files_than_the_limit_is_refused() -> None:
    protocol = _Protocol(max_files=3, max_bytes=1024)
    response = await _upload(protocol, [b"x"] * 4)
    assert response.status_code == 400
    assert "AGENT_MEDIA_MAX_FILES" in response.json()["detail"]
    assert protocol.sent == []


async def test_one_oversize_file_refuses_the_post() -> None:
    protocol = _Protocol(max_files=3, max_bytes=1024)
    response = await _upload(protocol, [b"x" * 10, b"x" * 1025])
    assert response.status_code == 400
    assert "'f1.bin' is over the 1024-byte limit" in response.json()["detail"]
    assert "AGENT_MEDIA_MAX_BYTES" in response.json()["detail"]
    assert protocol.sent == []


async def test_a_post_over_its_total_is_refused_before_the_rest_is_read() -> None:
    protocol = _Protocol(max_files=3, max_bytes=1024, max_post_bytes=1500)
    response = await _upload(protocol, [b"x" * 1000, b"x" * 1000, b"x" * 10])
    assert response.status_code == 400
    assert "MEDIA_MAX_BYTES_PER_POST" in response.json()["detail"]
    assert protocol.sent == []


async def test_a_post_at_the_limits_is_sent_whole() -> None:
    protocol = _Protocol(max_files=3, max_bytes=1024)
    response = await _upload(protocol, [b"a" * 1024, b"b" * 1024, b"c" * 1024])
    assert response.status_code == 200
    [files] = protocol.sent
    assert [data for data, _, _ in files] == [b"a" * 1024, b"b" * 1024, b"c" * 1024]


async def test_an_oversize_part_is_not_read_whole() -> None:
    limit = 1024
    source = io.BytesIO(b"x" * (10 * 1024 * 1024))
    upload = UploadFile(source, filename="big.bin")
    with pytest.raises(PartTooLarge) as refused:
        await read_part(upload, limit)
    assert refused.value.filename == "big.bin"
    # One chunk at most went past the limit.
    assert source.tell() <= limit + 64 * 1024


def test_helm_skill_limits_render_as_decimal_integers() -> None:
    import re
    import shutil
    import subprocess
    from pathlib import Path

    import yaml

    from switch_core.config import SwitchConfig

    repo_root = Path(__file__).resolve().parents[3]
    helpers = (
        repo_root / "deploy/remote/helm/switch/templates/_helpers.tpl"
    ).read_text(encoding="utf-8")

    expected_vars = (
        "SKILL_UPLOAD_MAX_BYTES",
        "SKILL_MAX_BYTES",
        "SKILL_MAX_FILE_BYTES",
        "SKILL_MAX_TOTAL_BYTES",
        "SKILL_MAX_EXTRA_FILES",
        "SKILL_MAX_PER_AGENT",
    )
    for var in expected_vars:
        match = re.search(rf"- name: {var}\n\s+value:\s*(.+)", helpers)
        assert match is not None, f"{var} missing from _helpers.tpl"
        expr = match.group(1)
        assert (
            'include "switch.skillLimitInt"' in expr
            or "| int64 | quote" in expr
            or 'printf "%d"' in expr
        ), (
            f"{var} must format as integer to avoid Helm float64 scientific notation: {expr}"
        )

    # Confirm SwitchConfig rejects Helm's float64 scientific notation while accepting integer strings.
    base_kwargs = {
        "db_host": "localhost",
        "db_port": "5432",
        "db_user": "switch",
        "db_password": "pw",
        "db_name": "switch",
        "id_server_name": "example.com",
        "agent_registration_token": "tok",
        "secret_keys": "k1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "gateway_admin_email": "admin@example.com",
        "gateway_admin_password": "password123456",
        "controller_token_secret": "b" * 32,
    }
    valid = SwitchConfig.model_validate(
        {**base_kwargs, "skill_upload_max_bytes": "26214400"}
    )
    assert valid.skill_upload_max_bytes == 26214400
    with pytest.raises(Exception, match="skill_upload_max_bytes"):
        SwitchConfig.model_validate(
            {**base_kwargs, "skill_upload_max_bytes": "2.62144e+07"}
        )

    if shutil.which("helm") is not None:
        rendered = subprocess.run(
            [
                "helm",
                "template",
                "test-rel",
                str(repo_root / "deploy/remote/helm/switch"),
                "-f",
                str(repo_root / "deploy/remote/helm/render-check-values.yaml"),
                "-s",
                "templates/switch-core/deployment.yaml",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        doc = yaml.safe_load(rendered)
        envs = {
            e["name"]: e["value"]
            for e in doc["spec"]["template"]["spec"]["containers"][0]["env"]
            if e["name"].startswith("SKILL_")
        }
        assert "SKILL_UPLOAD_MAX_BYTES" in envs
        for k, v in envs.items():
            assert isinstance(v, str) and v.isdigit(), f"{k}={v!r} is not a decimal int"
        parsed = SwitchConfig.model_validate(
            {**base_kwargs, **{k.lower(): v for k, v in envs.items()}}
        )
        assert parsed.skill_upload_max_bytes == int(envs["SKILL_UPLOAD_MAX_BYTES"])
