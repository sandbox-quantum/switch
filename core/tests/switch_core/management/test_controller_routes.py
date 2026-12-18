"""The controller-facing routes, end to end against Postgres.

Enrollment by one-time code, token exchange, credential rotation, the
assignment and its ETag, status reports and the state derived from them,
the operation lifecycle, and the bindings placement keeps in Core.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from pydantic import BaseModel, ConfigDict
from sqlalchemy import literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.types import SentMessage
from switch_core.config import ControllerRelease
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentControllerEnrollmentCode,
    ApiKey,
    AuditEvent,
)
from switch_core.db.models import AgentDefinition as AgentDefinitionRow
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.management.bindings import (
    TenantPlacements,
    binding_of,
    load_bindings,
    reconcile_bindings,
)
from switch_core.management.controller_routes import ASSIGNMENT_FORMAT
from switch_core.management.errors import (
    INVALID_LOG_KEYS,
    INVALID_LOG_WINDOW_S,
    ManagementError,
    ManagementRoute,
    _InvalidRequestLog,
    invalid_request_log,
)
from switch_core.management.schemas import (
    MAX_OPERATION_MESSAGE_CHARS,
    MAX_OPERATION_OUTPUT_BYTES,
    ControllerDescription,
    CreateManagedAgentRequest,
)
from switch_core.providers.registry import agent_providers
from tests.switch_core.management.harness import (
    SERVER_URL,
    EnrolledController,
    Harness,
    add_member,
    archive_changed,
    bearer,
    build_harness,
    cookies_for,
    create_managed_agent,
    definition,
    enroll_console,
    enroll_daemon,
    ensure_connected,
    fixture,
    platform,
    provider,
    report_status,
    report_status_only,
    set_archived,
    status_report,
)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


async def _report_row(
    harness: Harness, controller: EnrolledController
) -> tuple[int | None, datetime | None, str]:
    """The controller's stored report sequence, when it was received, and the
    row's version (`xmin`), which any rewrite of the row changes."""
    async with harness.session_factory() as session:
        row = (
            await session.execute(
                select(
                    AgentController.status_seq,
                    AgentController.last_seen_at,
                    literal_column("xmin::text"),
                ).where(AgentController.id == controller.controller_id)
            )
        ).one()
    return row[0], row[1], row[2]


async def _code(harness: Harness, owner_cookies: dict[str, str]) -> str:
    async with harness.client() as client:
        response = await client.post(
            "/gateway/management/enrollment-codes", cookies=owner_cookies
        )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["code"].startswith("swce_")
    return str(body["code"])


async def _expire_key(harness: Harness, secret: str) -> None:
    """Give the key behind `secret` an expiry that has passed, as a key made
    with one would have."""
    async with harness.session_factory() as session:
        await session.execute(
            update(ApiKey)
            .where(ApiKey.key_hash == hashlib.sha256(secret.encode()).hexdigest())
            .values(expires_at=harness.clock.now - timedelta(seconds=1))
        )
        await session.commit()


class TestEnrollmentCodes:
    async def test_a_code_names_the_server_to_enroll_against(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            response = await client.post(
                "/gateway/management/enrollment-codes", cookies=cookies_for(owner)
            )
        assert response.status_code == 201, response.text
        assert response.json()["server_url"] == SERVER_URL

    async def test_an_unconfigured_server_is_null_not_guessed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        harness = build_harness(session_factory, server_url=None)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            response = await client.post(
                "/gateway/management/enrollment-codes", cookies=cookies_for(owner)
            )
        assert response.status_code == 201, response.text
        assert response.json()["server_url"] is None
        assert response.json()["code"].startswith("swce_")


async def _enrollment(harness: Harness) -> dict:
    owner = await add_member(harness.session_factory, "ada")
    async with harness.client() as client:
        response = await client.post(
            "/gateway/management/enrollment-codes", cookies=cookies_for(owner)
        )
    assert response.status_code == 201, response.text
    body: dict = response.json()
    return body


class TestRemoteDevices:
    """Whether another device could enroll with the code. The code is issued
    whatever the answer: Switch Console enrolls the SSH hosts it sets up with
    one, a server it runs included."""

    async def test_a_reachable_public_address_takes_other_devices(
        self, harness: Harness
    ) -> None:
        body = await _enrollment(harness)
        assert body["remote_devices"] == {"supported": True, "reason": None}

    async def test_no_public_address_is_left_to_the_caller(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        body = await _enrollment(build_harness(session_factory, server_url=None))
        assert body["remote_devices"] == {"supported": True, "reason": None}

    async def test_a_server_switch_console_runs_takes_none(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        body = await _enrollment(
            build_harness(session_factory, deployment_kind="managed_by_console")
        )
        assert body["code"].startswith("swce_")
        assert body["remote_devices"]["supported"] is False
        reason = body["remote_devices"]["reason"]
        assert "Switch Console" in reason
        assert "Switch Cloud" in reason
        # Console rewrites the stack's configuration on every start, so a
        # setting is not something to send anyone to.
        assert "GATEWAY_PUBLIC_URL" not in reason

    @pytest.mark.parametrize(
        "server_url",
        [
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://127.0.1.1:8000",
            "http://[::1]:8000",
            "https://switch.localhost",
            "http://0.0.0.0:8000",
            "http://[::]:8000",
            "http://127.1:8000",
            "http://0:8000",
            "http://0.0.0.0.:8000",
            "http://[::ffff:127.0.0.1]:8000",
            "http://[::ffff:0.0.0.0]:8000",
        ],
    )
    async def test_a_loopback_public_address_takes_none(
        self, session_factory: async_sessionmaker[AsyncSession], server_url: str
    ) -> None:
        body = await _enrollment(build_harness(session_factory, server_url=server_url))
        assert body["code"].startswith("swce_")
        assert body["server_url"] == server_url
        assert body["remote_devices"]["supported"] is False
        reason = body["remote_devices"]["reason"]
        assert server_url in reason
        assert "GATEWAY_PUBLIC_URL" in reason


def _enroll_body(code: str) -> dict:
    body = fixture("enroll_request.json")
    body["proof"]["code"] = code
    return body


class TestEnrollmentByCode:
    async def test_a_code_enrolls_once(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))

        async with harness.client() as client:
            first = await client.post(
                "/v1/management/controllers/enroll", json=_enroll_body(code)
            )
            second = await client.post(
                "/v1/management/controllers/enroll", json=_enroll_body(code)
            )

        assert first.status_code == 201, first.text
        assert first.json()["credential"].startswith("swcc_")
        assert second.status_code == 401
        assert second.json()["error"]["code"] == "enrollment_code_invalid"

    async def test_the_enrolled_controller_belongs_to_the_codes_owner(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))
        async with harness.client() as client:
            enrolled = await client.post(
                "/v1/management/controllers/enroll", json=_enroll_body(code)
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert [c["id"] for c in listed.json()] == [enrolled.json()["controller_id"]]
        assert listed.json()[0]["kind"] == "daemon"
        assert listed.json()[0]["state"] == "unknown"
        assert listed.json()[0]["description"] == "The build box in the office"

    async def test_a_description_is_optional_at_enrollment(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))
        body = _enroll_body(code)
        del body["controller"]["description"]
        async with harness.client() as client:
            enrolled = await client.post("/v1/management/controllers/enroll", json=body)
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert enrolled.status_code == 201, enrolled.text
        assert listed.json()[0]["description"] is None

    async def test_an_overlong_description_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))
        body = _enroll_body(code)
        body["controller"]["description"] = "x" * 501
        async with harness.client() as client:
            refused = await client.post("/v1/management/controllers/enroll", json=body)
        assert refused.status_code == 422
        assert refused.json()["error"]["code"] == "validation_error"

    async def test_a_used_code_leaves_no_credential_behind(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))
        async with harness.client() as client:
            await client.post(
                "/v1/management/controllers/enroll", json=_enroll_body(code)
            )
        code_hash = hashlib.sha256(code.encode()).hexdigest()
        async with harness.session_factory() as session:
            assert await ApiKeyStore().get_by_hash(session, code_hash) is None
            row = (
                await session.execute(select(AgentControllerEnrollmentCode))
            ).scalar_one()
            assert row.used_at is not None
            assert row.controller_id is not None
            assert row.api_key_id is None

    async def test_an_expired_code_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))
        harness.clock.advance(minutes=11)
        async with harness.client() as client:
            response = await client.post(
                "/v1/management/controllers/enroll", json=_enroll_body(code)
            )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "enrollment_code_invalid"

    async def test_a_code_whose_key_has_expired_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        code = await _code(harness, cookies_for(owner))
        await _expire_key(harness, code)
        async with harness.client() as client:
            response = await client.post(
                "/v1/management/controllers/enroll", json=_enroll_body(code)
            )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "enrollment_code_invalid"

    async def test_an_unknown_code_is_refused(self, harness: Harness) -> None:
        async with harness.client() as client:
            response = await client.post(
                "/v1/management/controllers/enroll",
                json=_enroll_body("swce_not_issued_by_anyone"),
            )
        assert response.status_code == 401
        assert response.json() == {
            "error": {
                "code": "enrollment_code_invalid",
                "message": "The enrollment code is invalid, already used, or expired.",
                "retryable": False,
            }
        }

    async def test_a_malformed_body_is_a_validation_error(
        self, harness: Harness
    ) -> None:
        async with harness.client() as client:
            response = await client.post(
                "/v1/management/controllers/enroll", json={"proof": {}}
            )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"

    async def test_a_malformed_body_is_logged_by_shape_never_by_value(
        self, harness: Harness, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A refused enrolment says which field failed and how, so a client
        retrying a bad body can be told from a real refusal; the code it sent
        never reaches the log."""
        body = _enroll_body("swce_secret_value_never_logged")
        body["controller"]["platform"] = "plan9"
        invalid_request_log.reset()
        caplog.set_level("WARNING", logger="switch_core.management.errors")
        async with harness.client() as client:
            response = await client.post("/v1/management/controllers/enroll", json=body)
        assert response.status_code == 422
        (record,) = [
            r for r in caplog.records if r.name == "switch_core.management.errors"
        ]
        message = record.getMessage()
        assert message.startswith(
            "Management request refused as invalid (422): "
            "POST /v1/management/controllers/enroll: body.controller.platform: "
        )
        assert "swce_secret_value_never_logged" not in message
        assert "plan9" not in message


class _Inner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int


class _Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursors: dict[str, int] = {}
    items: list[_Inner] = []
    name: str = "x"


def _probe_app() -> FastAPI:
    router = APIRouter(route_class=ManagementRoute)

    @router.post("/v1/management/probe/{probe_id}")
    async def probe(probe_id: int, body: _Probe) -> dict:
        return {}

    app = FastAPI()
    app.include_router(router)
    return app


@pytest.mark.parametrize(
    ("body", "logged"),
    [
        ({"forged\nline": 1}, "body.<extra>: extra_forbidden"),
        (
            {"cursors": {"client key\r\nINFO forged": "x"}},
            "body.cursors.<extra>: int_parsing",
        ),
        (
            {"items": [{"count": 1}, {"count": "x"}]},
            "body.items.<index>.count: int_parsing",
        ),
        (
            {"items": [{"count": 1, "junk key": 2}]},
            "body.items.<index>.<extra>: extra_forbidden",
        ),
        ({"name": 5}, "body.name: string_type"),
    ],
)
async def test_an_invalid_request_logs_no_key_the_client_chose(
    caplog: pytest.LogCaptureFixture, body: dict, logged: str
) -> None:
    """Only a field the route declares, at that place, is logged by name: a
    key the client chose (an unknown field, a map's key) is `<extra>`, a list
    position `<index>`, and no control character gets through."""
    invalid_request_log.reset()
    caplog.set_level("WARNING", logger="switch_core.management.errors")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_probe_app()), base_url="http://t"
    ) as client:
        response = await client.post("/v1/management/probe/1", json=body)
    assert response.status_code == 422
    (record,) = [r for r in caplog.records if r.name == "switch_core.management.errors"]
    message = record.getMessage()
    assert message == (
        "Management request refused as invalid (422): "
        f"POST /v1/management/probe/{{probe_id}}: {logged}"
    )
    for chosen in ("forged", "client key", "junk key", "\n", "\r"):
        assert chosen not in message


async def test_a_bad_path_parameter_is_logged_by_its_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    invalid_request_log.reset()
    caplog.set_level("WARNING", logger="switch_core.management.errors")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_probe_app()), base_url="http://t"
    ) as client:
        response = await client.post("/v1/management/probe/not-a-number", json={})
    assert response.status_code == 422
    (record,) = [r for r in caplog.records if r.name == "switch_core.management.errors"]
    assert record.getMessage().endswith(
        "POST /v1/management/probe/{probe_id}: path.probe_id: int_parsing"
    )
    assert "not-a-number" not in record.getMessage()


def test_the_cap_remembers_a_bounded_number_of_shapes() -> None:
    log = _InvalidRequestLog()
    for n in range(INVALID_LOG_KEYS + 50):
        log.note("POST", "/r", f"shape {n}", 0.0)
    assert len(log._last) == INVALID_LOG_KEYS
    assert ("POST", "/r", "shape 0") not in log._last
    assert ("POST", "/r", f"shape {INVALID_LOG_KEYS + 49}") in log._last


def test_a_repeated_invalid_request_is_logged_once_a_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A client repeating the same bad body gets one line per window, the next
    carrying how many went unlogged; another shape is its own line."""
    log = _InvalidRequestLog()
    caplog.set_level("WARNING", logger="switch_core.management.errors")
    route = "/v1/management/controllers/enroll"
    for second in range(5):
        log.note("POST", route, "body.proof: missing", float(second))
    log.note("POST", route, "body.controller: missing", 5.0)
    log.note("POST", route, "body.proof: missing", INVALID_LOG_WINDOW_S + 1)
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [
        f"Management request refused as invalid (422): POST {route}: body.proof: missing",
        f"Management request refused as invalid (422): POST {route}: body.controller: missing",
        f"Management request refused as invalid (422): POST {route}: body.proof: missing"
        " (and 4 more since the last line)",
    ]


class TestTokenExchange:
    async def test_the_credential_buys_an_access_token(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
        assert controller.access_token.startswith("swct_")

    async def test_a_wrong_credential_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/token",
                json={"credential": "swcc_wrong"},
            )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_credential"

    async def test_a_credential_whose_key_has_expired_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await _expire_key(harness, controller.credential)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/token",
                json={"credential": controller.credential},
            )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_credential"

    async def test_a_credential_for_another_controller_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            first = await enroll_console(harness, client, owner, "one")
            second = await enroll_console(harness, client, owner, "two")
            response = await client.post(
                f"/v1/management/controllers/{second.controller_id}/token",
                json={"credential": first.credential},
            )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_credential"

    async def test_a_revoked_controllers_credential_no_longer_exchanges(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=cookies_for(owner),
            )
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/token",
                json={"credential": controller.credential},
            )
        # Revocation deletes the credential, so it no longer resolves at all.
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_credential"

    async def test_a_revoked_controllers_exchange_is_counted_as_a_refusal(
        self, harness: Harness
    ) -> None:
        """The refusal a revoked controller really hits is on the public
        token route, answered by the management routes themselves: counted
        there, by code and kind of route only (observability)."""
        from switch_core.observability.metrics import (
            MetricsRegistry,
            install,
            uninstall,
        )

        owner = await add_member(harness.session_factory, "ada")
        registry = MetricsRegistry()
        install(registry)
        try:
            async with harness.client() as client:
                controller = await enroll_console(harness, client, owner)
                await client.delete(
                    f"/gateway/management/controllers/{controller.controller_id}",
                    cookies=cookies_for(owner),
                )
                response = await client.post(
                    f"/v1/management/controllers/{controller.controller_id}/token",
                    json={"credential": controller.credential},
                )
            counted = {
                (dict(p.attributes)["reason"], dict(p.attributes)["route"]): p.value
                for payload in registry.collect()
                if payload.name == "switch.controller.credential_refusals"
                for p in payload.numbers
            }
        finally:
            uninstall()
        assert response.status_code == 401
        assert counted == {("invalid_credential", "management"): 1.0}


class TestCredentialRotation:
    async def test_rotation_replaces_the_credential(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            rotated = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/credential/rotate",
                headers=controller.headers,
            )
            old = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/token",
                json={"credential": controller.credential},
            )
            new = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/token",
                json={"credential": rotated.json()["credential"]},
            )
        assert rotated.status_code == 200
        assert old.status_code == 401
        assert new.status_code == 200


class TestAssignment:
    async def test_carries_each_agents_isolation(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            for name, body in (
                ("shared-one", definition()),
                ("isolated-one", definition(isolation="isolated")),
            ):
                created = await create_managed_agent(
                    client,
                    owner,
                    name=name,
                    controller_id=controller.controller_id,
                    definition_body=body,
                )
                assert created.status_code == 201, created.text
            refused = await create_managed_agent(
                client,
                owner,
                name="sandboxed",
                controller_id=controller.controller_id,
                definition_body=definition(isolation="sandboxed"),
            )
            assignment = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/assignment",
                headers=controller.headers,
            )

        isolation = {
            entry["definition"]["name"]: entry["definition"]["isolation"]
            for entry in assignment.json()["agents"]
        }
        assert isolation == {"shared-one": "shared", "isolated-one": "isolated"}
        assert refused.status_code == 422

    async def test_etag_and_not_modified(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            path = f"/v1/management/controllers/{controller.controller_id}/assignment"
            first = await client.get(path, headers=controller.headers)
            etag = first.headers["ETag"]
            unchanged = await client.get(
                path, headers={**controller.headers, "If-None-Match": etag}
            )
            # Saved under an earlier definition format: pulled again in full.
            earlier_format = await client.get(
                path, headers={**controller.headers, "If-None-Match": '"0"'}
            )
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            changed = await client.get(
                path, headers={**controller.headers, "If-None-Match": etag}
            )

        assert first.status_code == 200
        assert first.json() == {"revision": 0, "agents": []}
        assert etag == f'"{ASSIGNMENT_FORMAT}-0"'
        assert unchanged.status_code == 304
        assert unchanged.headers["ETag"] == etag
        assert earlier_format.status_code == 200
        assert created.status_code == 201, created.text
        assert changed.status_code == 200
        assert changed.headers["ETag"] == f'"{ASSIGNMENT_FORMAT}-1"'
        [entry] = changed.json()["agents"]
        assert entry["agent_id"] == created.json()["agent_id"]
        assert entry["revision"] == 1
        assert entry["definition"]["name"] == "reviewer"

    async def test_another_controllers_assignment_is_forbidden(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            first = await enroll_console(harness, client, owner, "one")
            second = await enroll_console(harness, client, owner, "two")
            response = await client.get(
                f"/v1/management/controllers/{second.controller_id}/assignment",
                headers=first.headers,
            )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"


class TestStatus:
    async def test_a_connected_controller_is_online_however_old_its_report(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await report_status(client, controller, 5)
            online = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
            harness.clock.advance(seconds=3 * 60 + 1)
            stale = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "assignment_revision": 0,
            "report_within_s": 60,
            # No `wait_limit_seconds`: a v2 box's only (sweep row 6).
            "controller_release": None,
            "feature_flags": {"grok_build": False},
            "offered_providers": [p.id for p in agent_providers()],
        }
        assert online.json()[0]["release"] is None
        assert online.json()[0]["state"] == "online"
        assert online.json()[0]["status"]["seq"] == 5
        assert stale.json()[0]["state"] == "online"

    async def test_an_unchanged_report_from_an_attached_controller_writes_nothing(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1)
            harness.clock.advance(seconds=61)
            # A full status interval after the socket attached: stored, and from
            # here on an unchanged report need not be.
            await report_status(client, controller, 2)
            settled = await _report_row(harness, controller)
            harness.clock.advance(seconds=60)
            # Only what moves on every report moved.
            report = status_report(3)
            report["observed_at"] = "2026-01-01T00:02:00Z"
            report["machine"]["disk_free_bytes"] -= 1
            unchanged = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            after_unchanged = await _report_row(harness, controller)
            changed = await report_status(
                client, controller, 4, providers=[provider("codex")]
            )
            after_changed = await _report_row(harness, controller)
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json() == {
            "assignment_revision": 0,
            "report_within_s": 60,
            "controller_release": None,
            "feature_flags": {"grok_build": False},
            "offered_providers": [p.id for p in agent_providers()],
        }
        # The same row version: the report did not rewrite the row.
        assert after_unchanged == settled
        assert changed.status_code == 200, changed.text
        assert after_changed[0] == 4
        assert after_changed[2] != settled[2]

    @pytest.mark.parametrize(
        ("features", "expected"),
        [
            # Run by Console or as a service: it restarts itself when asked.
            (["provider.login.browser", "controller.restart"], True),
            # Run by hand: ending it would only stop it.
            (["provider.login.browser", "controller.unsupervised"], False),
            # Today's release: it lists features, but neither of these.
            (["provider.login.browser", "skills.isolated"], None),
            # Older than the list of features: it can't say.
            (None, None),
        ],
    )
    async def test_the_view_says_whether_the_controller_restarts_itself(
        self, harness: Harness, features: list[str] | None, expected: bool | None
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        if features is None:
            del report["controller"]["features"]
        else:
            report["controller"]["features"] = features
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await ensure_connected(client, controller)
            reported = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert reported.status_code == 200, reported.text
        assert listed.json()[0]["can_restart"] is expected

    async def test_a_report_with_features_the_row_lacks_is_stored(
        self, harness: Harness
    ) -> None:
        """A report sent before the row kept features (the same status, the
        column still null) is stored again rather than skipped as unchanged."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1)
            harness.clock.advance(seconds=61)
            await report_status(client, controller, 2)
            async with tenant_session(
                harness.session_factory, TENANT_ZERO_ID
            ) as session:
                await session.execute(
                    update(AgentController)
                    .where(AgentController.id == controller.controller_id)
                    .values(features=None)
                )
                await session.commit()
            settled = await _report_row(harness, controller)
            before = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
            harness.clock.advance(seconds=60)
            await report_status(client, controller, 3)
            stored = await _report_row(harness, controller)
            after = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert before.json()[0]["browser_sign_in"] is False
        assert stored[0] == 3
        assert stored[2] != settled[2]
        assert after.json()[0]["browser_sign_in"] is True

    async def test_an_unchanged_report_is_stored_once_the_stored_one_is_old(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1)
            harness.clock.advance(seconds=61)
            await report_status(client, controller, 2)
            harness.clock.advance(seconds=5 * 60)
            await report_status(client, controller, 3)
            row = await _report_row(harness, controller)
        assert row[:2] == (3, harness.clock.now)

    async def test_every_report_is_stored_until_one_a_status_interval_after_attaching(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1)
            harness.clock.advance(seconds=30)
            await report_status(client, controller, 2)
            row = await _report_row(harness, controller)
        assert row[:2] == (2, harness.clock.now)

    async def test_every_report_is_stored_without_an_attached_socket(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status_only(client, controller, 1)
            harness.clock.advance(seconds=61)
            await report_status_only(client, controller, 2)
            harness.clock.advance(seconds=60)
            await report_status_only(client, controller, 3)
            row = await _report_row(harness, controller)
        assert row[:2] == (3, harness.clock.now)

    async def test_an_older_seq_is_ignored_but_answered(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 7, providers=[provider("claude")])
            older = await report_status(
                client, controller, 6, providers=[provider("codex")]
            )
            same = await report_status(
                client, controller, 7, providers=[provider("codex")]
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert older.status_code == 200
        assert same.status_code == 200
        status = listed.json()[0]["status"]
        assert status["seq"] == 7
        assert [p["provider"] for p in status["providers"]] == ["claude"]

    async def test_a_failed_agent_without_a_reason_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = fixture("status_request.json")
        del report["agents"][1]["reason"]
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"

    async def test_an_oversized_report_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = fixture("status_request.json")
        report["agents"][0]["detail"] = "x" * (64 * 1024)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "validation_error"

    async def test_an_unsupported_protocol_version_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=fixture("status_request.json"),
                headers={**controller.headers, "Switch-Controller-Protocol": "1"},
            )
            accepted = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=fixture("status_request.json"),
                headers={**controller.headers, "Switch-Controller-Protocol": "2"},
            )
        assert response.status_code == 426
        assert response.json()["error"]["code"] == "protocol_unsupported"
        assert response.headers["Switch-Controller-Protocol-Accepts"] == "2-2"
        assert accepted.status_code == 200
        assert accepted.headers["Switch-Controller-Protocol-Accepts"] == "2-2"


_RELEASE = ControllerRelease(
    version="0.31.0",
    url="https://example.com/switch-agent-controller-0.31.0.tgz",
    sha256="b" * 64,
)


class TestControllerFeatureFlags:
    async def test_the_status_answer_carries_grok_build_on(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # A controller makes the `cursor` provider Grok Build on its machine
        # only when its server says so.
        harness = build_harness(session_factory, grok_build=True)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await report_status(client, controller, 1)
        assert response.status_code == 200, response.text
        assert response.json()["feature_flags"] == {"grok_build": True}


class TestControllerRelease:
    @pytest.fixture
    def harness(self, session_factory: async_sessionmaker[AsyncSession]) -> Harness:
        return build_harness(session_factory, controller_release=_RELEASE)

    async def test_the_status_answer_names_the_release_and_the_owner_sees_it(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        report["update"] = {"target": "0.31.0", "state": "waiting_idle"}
        async with harness.client() as client:
            controller = await enroll_daemon(harness, client, owner)
            await ensure_connected(client, controller)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert response.status_code == 200, response.text
        assert response.json()["controller_release"] == {
            "version": "0.31.0",
            "url": "https://example.com/switch-agent-controller-0.31.0.tgz",
            "sha256": "b" * 64,
        }
        view = listed.json()[0]
        assert view["release"] == {
            "wanted": "0.31.0",
            "running": "0.1.0",
            "current": False,
            "behind": True,
        }
        assert view["status"]["update"] == {"target": "0.31.0", "state": "waiting_idle"}

    async def test_a_controller_on_the_release_is_current(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        report["controller"]["version"] = "0.31.0"
        async with harness.client() as client:
            controller = await enroll_daemon(harness, client, owner)
            await ensure_connected(client, controller)
            await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        view = listed.json()[0]
        assert view["version"] == "0.31.0"
        assert view["release"] == {
            "wanted": "0.31.0",
            "running": "0.31.0",
            "current": True,
            "behind": False,
        }
        assert "update" not in view["status"]

    async def test_a_controller_ahead_of_the_release_is_not_behind(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        report["controller"]["version"] = "0.32.0"
        async with harness.client() as client:
            controller = await enroll_daemon(harness, client, owner)
            await ensure_connected(client, controller)
            await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        release = listed.json()[0]["release"]
        assert (release["current"], release["behind"]) == (False, False)

    async def test_a_console_controller_is_told_no_release(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await report_status(client, controller, 1)
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert response.status_code == 200, response.text
        assert response.json()["controller_release"] is None
        assert listed.json()[0]["release"] is None

    async def test_a_controller_console_updates_is_told_no_release(
        self, harness: Harness
    ) -> None:
        """One Switch Console runs on an SSH host enrolls as a daemon, but
        follows Console's bundle, not the release Core names."""
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        report["controller"]["updated_by"] = "console"
        async with harness.client() as client:
            controller = await enroll_daemon(harness, client, owner)
            await ensure_connected(client, controller)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert response.status_code == 200, response.text
        assert response.json()["controller_release"] is None
        view = listed.json()[0]
        assert view["release"] is None
        assert view["status"]["controller"]["updated_by"] == "console"

    async def test_a_dev_build_is_named_no_stable_release_and_the_view_says_why(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        report["controller"]["version"] = "0.31.0-dev.5.gabc1234"
        async with harness.client() as client:
            controller = await enroll_daemon(harness, client, owner)
            await ensure_connected(client, controller)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert response.status_code == 200, response.text
        assert response.json()["controller_release"] is None
        view = listed.json()[0]
        assert view["release"] is None
        assert view["release_withheld"] == {
            "reason": "different_line",
            "named": "0.31.0",
            "running": "0.31.0-dev.5.gabc1234",
        }

    async def test_a_controller_that_updates_itself_is_told_the_release(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        report = status_report(1)
        report["controller"]["updated_by"] = "self"
        async with harness.client() as client:
            controller = await enroll_daemon(harness, client, owner)
            await ensure_connected(client, controller)
            response = await client.put(
                f"/v1/management/controllers/{controller.controller_id}/status",
                json=report,
                headers=controller.headers,
            )
        assert response.status_code == 200, response.text
        assert response.json()["controller_release"]["version"] == "0.31.0"


async def _placed_agent(
    harness: Harness, client, controller: EnrolledController, name: str = "reviewer"
) -> str:
    await report_status(client, controller, 1, providers=[provider("claude")])
    created = await create_managed_agent(
        client, controller.owner, name=name, controller_id=controller.controller_id
    )
    assert created.status_code == 201, created.text
    return str(created.json()["agent_id"])


async def _operation(client, controller: EnrolledController, **body) -> dict:
    response = await client.post(
        "/gateway/management/operations",
        json={"controller_id": controller.controller_id, **body},
        cookies=cookies_for(controller.owner),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


class TestOperations:
    async def test_the_lifecycle(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            created = await _operation(
                client, controller, kind="agent.restart", agent_id=agent_id
            )
            listed = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                params={"state": "pending"},
                headers=controller.headers,
            )
            claim_path = f"/v1/management/operations/{created['id']}/claim"
            claimed = await client.post(claim_path, headers=controller.headers)
            again = await client.post(claim_path, headers=controller.headers)
            relisted = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                headers=controller.headers,
            )
            progress = await client.post(
                f"/v1/management/operations/{created['id']}/progress",
                json={"message": "restarting"},
                headers=controller.headers,
            )
            result_path = f"/v1/management/operations/{created['id']}/result"
            done = await client.post(
                result_path,
                json=fixture("operation_result_succeeded.json"),
                headers=controller.headers,
            )
            repeat = await client.post(
                result_path,
                json=fixture("operation_result_failed.json"),
                headers=controller.headers,
            )
            claim_after = await client.post(claim_path, headers=controller.headers)
            history = await client.get(
                "/gateway/management/operations",
                params={"controller_id": controller.controller_id, "full": "true"},
                cookies=cookies_for(owner),
            )

        assert created["state"] == "pending"
        assert [op["id"] for op in listed.json()["operations"]] == [created["id"]]
        assert "lease_expires_at" not in listed.json()["operations"][0]
        assert claimed.status_code == 200
        assert "lease_expires_at" in claimed.json()
        assert again.status_code == 200
        assert again.json() == claimed.json()
        assert relisted.json()["operations"] == []
        assert progress.status_code == 204
        assert done.status_code == 204
        assert repeat.status_code == 204
        assert claim_after.status_code == 409
        assert claim_after.json()["error"]["code"] == "already_claimed"
        [op] = history.json()
        assert op["state"] == "succeeded"
        assert op["result"] == fixture("operation_result_succeeded.json")

    async def test_a_list_leaves_out_outputs_unless_asked(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            created = await _operation(
                client, controller, kind="agent.restart", agent_id=agent_id
            )
            await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=controller.headers,
            )
            await client.post(
                f"/v1/management/operations/{created['id']}/result",
                json=fixture("operation_result_succeeded.json"),
                headers=controller.headers,
            )
            listed = await client.get(
                "/gateway/management/operations", cookies=cookies_for(owner)
            )
            full = await client.get(
                "/gateway/management/operations",
                params={"full": "true"},
                cookies=cookies_for(owner),
            )

        assert listed.json()[0]["result"] == {"outcome": "succeeded"}
        assert full.json()[0]["result"] == fixture("operation_result_succeeded.json")

    @pytest.mark.parametrize(
        ("result", "names"),
        [
            (
                {
                    "outcome": "succeeded",
                    "output": {"log": "x" * MAX_OPERATION_OUTPUT_BYTES},
                },
                "The operation's output",
            ),
            (
                {
                    "outcome": "failed",
                    "error": {
                        "code": "internal",
                        "message": "x" * (MAX_OPERATION_MESSAGE_CHARS + 1),
                    },
                },
                "The operation's error message",
            ),
        ],
    )
    async def test_an_oversize_result_is_refused_and_the_operation_fails(
        self, harness: Harness, result: dict, names: str
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            created = await _operation(
                client, controller, kind="agent.restart", agent_id=agent_id
            )
            await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=controller.headers,
            )
            refused = await client.post(
                f"/v1/management/operations/{created['id']}/result",
                json=result,
                headers=controller.headers,
            )
            history = await client.get(
                "/gateway/management/operations",
                params={"full": "true"},
                cookies=cookies_for(owner),
            )

        assert refused.status_code == 413
        assert refused.json()["error"]["code"] == "validation_error"
        assert names in refused.json()["error"]["message"]
        [op] = history.json()
        assert op["state"] == "failed"
        assert op["result"]["error"]["code"] == "validation_error"
        assert names in op["result"]["error"]["message"]
        assert "output" not in op["result"]

    async def test_an_expired_lease_is_offered_again(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            created = await _operation(
                client,
                controller,
                kind="provider.recheck",
                params={"provider": "claude"},
            )
            await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=controller.headers,
            )
            harness.clock.advance(minutes=5, seconds=1)
            listed = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                headers=controller.headers,
            )
            reclaimed = await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=controller.headers,
            )
        assert [op["id"] for op in listed.json()["operations"]] == [created["id"]]
        assert reclaimed.status_code == 200

    async def test_an_operation_left_open_expires(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            created = await _operation(
                client,
                controller,
                kind="provider.recheck",
                params={"provider": "claude"},
            )
            harness.clock.advance(hours=2)
            # Created at the database's clock; the test clock moving past the
            # TTL is what makes it overdue.
            listed = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/operations",
                headers=controller.headers,
            )
            claimed = await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=controller.headers,
            )
        assert listed.json()["operations"] == []
        assert claimed.status_code == 410
        assert claimed.json()["error"]["code"] == "lease_expired"

    async def test_a_cancelled_operation_cannot_be_claimed(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            created = await _operation(
                client, controller, kind="agent.restart", agent_id=agent_id
            )
            # Unmanaging the agent cancels its open operations.
            await client.delete(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            claimed = await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=controller.headers,
            )
        assert claimed.status_code == 410
        assert claimed.json()["error"]["code"] == "cancelled"

    async def test_a_result_before_a_claim_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            created = await _operation(
                client,
                controller,
                kind="provider.recheck",
                params={"provider": "claude"},
            )
            response = await client.post(
                f"/v1/management/operations/{created['id']}/result",
                json=fixture("operation_result_succeeded.json"),
                headers=controller.headers,
            )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "lease_expired"

    async def test_another_controllers_operation_is_not_found(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            first = await enroll_console(harness, client, owner, "one")
            second = await enroll_console(harness, client, owner, "two")
            created = await _operation(
                client, first, kind="provider.recheck", params={"provider": "claude"}
            )
            response = await client.post(
                f"/v1/management/operations/{created['id']}/claim",
                headers=second.headers,
            )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    @pytest.mark.parametrize("kind", ["agent.start", "session.open", "rm -rf"])
    async def test_an_unsupported_kind_is_refused(
        self, harness: Harness, kind: str
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            response = await client.post(
                "/gateway/management/operations",
                json={"controller_id": controller.controller_id, "kind": kind},
                cookies=cookies_for(owner),
            )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "operation_unsupported"


class TestPlacementBindsTheAgentInCore:
    async def test_placing_moving_and_removing_rebind_it(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        presence = harness.protocol.connections.controllers
        async with harness.client() as client:
            first = await enroll_console(harness, client, owner, "one")
            second = await enroll_console(harness, client, owner, "two")
            agent_id = await _placed_agent(harness, client, first)
            placed = presence.binding(agent_id)
            await report_status(client, second, 1, providers=[provider("claude")])
            moved = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"controller_id": second.controller_id},
                cookies=cookies_for(owner),
            )
            after_move = presence.binding(agent_id)
            first_assignment = await client.get(
                f"/v1/management/controllers/{first.controller_id}/assignment",
                headers=first.headers,
            )
            second_assignment = await client.get(
                f"/v1/management/controllers/{second.controller_id}/assignment",
                headers=second.headers,
            )
            removed = await client.delete(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )

        assert placed is not None
        assert placed.controller_id == first.controller_id
        assert moved.status_code == 200, moved.text
        assert moved.json()["revision"] == 2
        assert (
            after_move is not None and after_move.controller_id == second.controller_id
        )
        assert first_assignment.json() == {"revision": 2, "agents": []}
        assert [a["agent_id"] for a in second_assignment.json()["agents"]] == [agent_id]
        assert removed.status_code == 200, removed.text
        assert presence.binding(agent_id) is None

    async def test_the_wanted_state_reaches_the_binding(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        presence = harness.protocol.connections.controllers
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            running = presence.binding(agent_id)
            stop = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"desired_state": "stopped"},
                cookies=cookies_for(owner),
            )
            stopped = presence.binding(agent_id)
            presence.unbind(agent_id, "unassigned")
            await harness.management.load_bindings()
            reloaded = presence.binding(agent_id)
            start = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"desired_state": "running"},
                cookies=cookies_for(owner),
            )
            started = presence.binding(agent_id)

        assert stop.status_code == 200, stop.text
        assert start.status_code == 200, start.text
        assert running is not None and running.running is True
        assert stopped is not None and stopped.running is False
        assert presence.is_stopped(agent_id) is False
        assert reloaded is not None and reloaded.running is False
        assert started is not None and started.running is True

    async def test_an_unplaced_agent_is_not_bound(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            created = await create_managed_agent(
                client, owner, name="idle", controller_id=None
            )
        assert created.status_code == 201, created.text
        assert (
            harness.protocol.connections.controllers.binding(created.json()["agent_id"])
            is None
        )

    async def test_bindings_are_loaded_from_every_tenant_at_startup(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
        presence = harness.protocol.connections.controllers
        presence.unbind(agent_id, "unassigned")
        assert presence.binding(agent_id) is None

        loaded = await harness.management.load_bindings()

        assert loaded == 1
        binding = presence.binding(agent_id)
        assert binding is not None
        assert binding.controller_id == controller.controller_id
        assert binding.controller_name == "laptop"
        assert not presence.is_revoked(controller.controller_id)

    async def test_a_revoked_controller_reads_as_revoked_after_a_restart(
        self, harness: Harness
    ) -> None:
        """An agent still placed on a revoked controller: one revoked before
        removing a device took its agents off it."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner, "workstation")
            agent_id = await _placed_agent(harness, client, controller)
        async with harness.session_factory() as session:
            await session.execute(
                update(AgentController)
                .where(AgentController.id == controller.controller_id)
                .values(revoked_at=datetime.now(UTC))
            )
            await session.commit()
        restarted = AgentConnectionRegistry().controllers

        await load_bindings(
            session_factory=harness.session_factory,
            definitions=harness.management.service.definitions,
            presence=restarted,
        )

        binding = restarted.binding(agent_id)
        assert binding is not None and binding.controller_name == "workstation"
        assert restarted.is_revoked(controller.controller_id)


def _desired_states(assignment: httpx.Response) -> dict[str, str]:
    assert assignment.status_code == 200, assignment.text
    return {
        entry["agent_id"]: entry["desired_state"]
        for entry in assignment.json()["agents"]
    }


class TestAnArchivedWorkspace:
    async def test_every_agent_is_assigned_stopped_until_it_is_restored(
        self, harness: Harness
    ) -> None:
        """Kept in the assignment rather than left out, which would have the
        controller remove it; and the owner's own state back on Restore."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            running = await create_managed_agent(
                client, owner, name="runner", controller_id=controller.controller_id
            )
            stopped = await create_managed_agent(
                client,
                owner,
                name="idler",
                controller_id=controller.controller_id,
                desired_state="stopped",
            )
            path = f"/v1/management/controllers/{controller.controller_id}/assignment"
            before = await client.get(path, headers=controller.headers)
            await set_archived(harness, archived=True)
            await archive_changed(harness)
            archived = await client.get(path, headers=controller.headers)
            await set_archived(harness, archived=False)
            await archive_changed(harness)
            restored = await client.get(path, headers=controller.headers)

        assert running.status_code == 201, running.text
        assert stopped.status_code == 201, stopped.text
        runner, idler = running.json()["agent_id"], stopped.json()["agent_id"]
        assert _desired_states(before) == {runner: "running", idler: "stopped"}
        assert _desired_states(archived) == {runner: "stopped", idler: "stopped"}
        assert _desired_states(restored) == {runner: "running", idler: "stopped"}
        revision = before.json()["revision"]
        assert archived.json()["revision"] == revision + 1
        assert restored.json()["revision"] == revision + 2

    async def test_the_binding_stops_here_and_after_a_restart_until_restored(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        presence = harness.protocol.connections.controllers
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
        await set_archived(harness, archived=True)
        await archive_changed(harness)
        archived = presence.binding(agent_id)
        presence.unbind(agent_id, "unassigned")
        await harness.management.load_bindings()
        reloaded = presence.binding(agent_id)
        await set_archived(harness, archived=False)
        await archive_changed(harness)
        restored = presence.binding(agent_id)

        assert archived is not None and archived.running is False
        assert reloaded is not None and reloaded.running is False
        assert restored is not None and restored.running is True

    async def test_a_process_not_told_finds_the_archive_on_its_next_recheck(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        presence = harness.protocol.connections.controllers
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
        fingerprints: dict[str, TenantPlacements] = {}

        async def recheck() -> None:
            await reconcile_bindings(
                session_factory=harness.session_factory,
                definitions=harness.management.service.definitions,
                presence=presence,
                fingerprints=fingerprints,
            )

        await recheck()
        before = presence.binding(agent_id)

        await set_archived(harness, archived=True)
        await recheck()
        after = presence.binding(agent_id)

        assert before is not None and before.running is True
        assert after is not None and after.running is False

    async def test_nothing_new_is_set_up_in_it(self, harness: Harness) -> None:
        """No enrollment code, controller or managed agent: none would ever
        run there. Asked of the service, since nobody but an org admin could
        reach these routes in an archived workspace at all."""
        owner = await add_member(harness.session_factory, "ada")
        await set_archived(harness, archived=True)
        service = harness.management.service
        description = ControllerDescription.model_validate(
            {
                "name": "laptop",
                "kind": "console",
                "platform": platform(),
                "version": "1",
            }
        )
        request = CreateManagedAgentRequest.model_validate(
            {
                "name": "runner",
                "description": "",
                "controller_id": None,
                "desired_state": "running",
                "definition": definition(),
            }
        )
        refusals = []
        async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
            for attempt in (
                lambda: service.issue_enrollment_code(session, owner_id=owner.id),
                lambda: service.create_controller(
                    session,
                    owner_id=owner.id,
                    description=description,
                    public_key=None,
                ),
                lambda: service.check_new_managed_agent(
                    session, TENANT_ZERO_ID, owner.id, request
                ),
            ):
                with pytest.raises(ManagementError) as refused:
                    await attempt()
                refusals.append((refused.value.status_code, refused.value.code))

        assert refusals == [(409, "workspace_archived")] * 3

    def test_a_binding_in_an_archived_workspace_is_not_running(self) -> None:
        controller = AgentController(id="c-1", name="laptop")
        row = AgentDefinitionRow(
            agent_id="a-1", controller_id="c-1", desired_state="running"
        )

        archived = binding_of(
            "t-1", row, controller, workspace_archived=True, agent_suspended=False
        )
        suspended = binding_of(
            "t-1", row, controller, workspace_archived=False, agent_suspended=True
        )
        live = binding_of(
            "t-1", row, controller, workspace_archived=False, agent_suspended=False
        )

        assert archived.running is False
        assert suspended.running is False
        assert live.running is True


class TestTheRestartNotice:
    """The box's controller tells a room, as its agent, that a
    restart cut a turn off. Core posts its own text under `restart:<turn>`, so
    a retry can't post twice (the keyed send itself is tested against Postgres
    in tests/switch_core/transport/test_keyed_send.py)."""

    @staticmethod
    def _recording(harness: Harness, monkeypatch: pytest.MonkeyPatch, raises=None):
        sent: list[dict] = []

        async def send_message(agent_id, room_id, content, thread_id=None, **kwargs):
            if raises is not None:
                raise raises
            sent.append(
                {
                    "agent_id": agent_id,
                    "room_id": room_id,
                    "content": content,
                    "thread_id": thread_id,
                    **kwargs,
                }
            )
            return SentMessage(event_id="$notice", trust=None)

        monkeypatch.setattr(harness.protocol, "send_message", send_message)
        return sent

    async def test_it_posts_cores_text_as_the_agent_under_the_turns_key(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/restart-notice",
                json={
                    "room_id": "room-1",
                    "thread_id": "$thread",
                    "turn_id": "cut-off",
                },
                headers=controller.headers,
            )
        assert response.status_code == 200, response.text
        assert response.json() == {"event_id": "$notice"}
        async with harness.session_factory() as db:
            audited = (
                (
                    await db.execute(
                        # Main audits the agent's registration too; only the
                        # notice is this test's.
                        select(AuditEvent).where(
                            AuditEvent.target_id == agent_id,
                            AuditEvent.action == "agent.restart_notice_posted",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert [(e.action, e.actor_user_id) for e in audited] == [
            ("agent.restart_notice_posted", None)
        ]
        assert audited[0].details == {
            "by": "controller",
            "controller_id": controller.controller_id,
            "room_id": "room-1",
            "thread_id": "$thread",
            "turn_id": "cut-off",
            "event_id": "$notice",
        }
        assert sent == [
            {
                "agent_id": agent_id,
                "room_id": "room-1",
                "content": (
                    "I was restarted while working on this and lost my reply. "
                    "Please send it again."
                ),
                "thread_id": "$thread",
                "client_txn_id": "restart:cut-off",
            }
        ]

    async def test_a_retry_keeps_its_audit_row_marked_deduplicated(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            for _ in range(2):
                response = await client.post(
                    f"/v1/management/controllers/{controller.controller_id}"
                    f"/agents/{agent_id}/restart-notice",
                    json={"room_id": "room-1", "turn_id": "cut-off"},
                    headers=controller.headers,
                )
                assert response.status_code == 200, response.text
        async with harness.session_factory() as db:
            audited = (
                (
                    await db.execute(
                        select(AuditEvent)
                        .where(
                            AuditEvent.target_id == agent_id,
                            AuditEvent.action == "agent.restart_notice_posted",
                        )
                        .order_by(AuditEvent.occurred_at)
                    )
                )
                .scalars()
                .all()
            )
        assert [event.details.get("deduplicated") for event in audited] == [None, True]

    async def test_it_refuses_an_agent_another_controller_runs(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            theirs = await enroll_console(harness, client, owner, name="other")
            agent_id = await _placed_agent(harness, client, theirs)
            mine = await enroll_daemon(harness, client, owner)
            response = await client.post(
                f"/v1/management/controllers/{mine.controller_id}"
                f"/agents/{agent_id}/restart-notice",
                json={"room_id": "room-1", "turn_id": "cut-off"},
                headers=mine.headers,
            )
            as_the_other = await client.post(
                f"/v1/management/controllers/{theirs.controller_id}"
                f"/agents/{agent_id}/restart-notice",
                json={"room_id": "room-1", "turn_id": "cut-off"},
                headers=mine.headers,
            )
        assert response.status_code == 404, response.text
        assert as_the_other.status_code in (401, 403), as_the_other.text
        assert sent == []

    async def test_it_takes_no_text_from_the_controller(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/restart-notice",
                json={"room_id": "room-1", "turn_id": "cut-off", "body": "anything"},
                headers=controller.headers,
            )
        assert response.status_code in (400, 422), response.text
        assert sent == []

    async def test_a_room_the_agent_may_not_post_in_is_refused(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._recording(
            harness,
            monkeypatch,
            raises=PermissionError("Agent is not a member of this room"),
        )
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/restart-notice",
                json={"room_id": "room-1", "turn_id": "cut-off"},
                headers=controller.headers,
            )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "forbidden"


class TestNoticeKeysArePlain:
    """What goes into a sender's key and the audit record is
    plain characters only, for the restart notice's `turn_id` and the reset
    line's `command_id` as for the rest notice's key."""

    @pytest.mark.parametrize(
        "route,field", [("restart-notice", "turn_id"), ("reset-refused", "command_id")]
    )
    @pytest.mark.parametrize(
        "value", ["has space", "a/b", "turn\u00e9", "a\nb", "abc\n", "x" * 201]
    )
    async def test_a_key_that_is_not_plain_is_refused(
        self,
        harness: Harness,
        monkeypatch: pytest.MonkeyPatch,
        route: str,
        field: str,
        value: str,
    ) -> None:
        sent = TestTheRestartNotice._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/agents/{agent_id}/{route}",
                json={"room_id": "room-1", field: value},
                headers=controller.headers,
            )
        assert response.status_code in (400, 422), response.text
        assert sent == []

    async def test_a_uuid_turn_id_is_still_taken(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = TestTheRestartNotice._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/agents/{agent_id}/restart-notice",
                json={
                    "room_id": "room-1",
                    "turn_id": "7f1c0000-0000-4000-8000-000000000001",
                },
                headers=controller.headers,
            )
        assert response.status_code == 200, response.text
        assert [item["client_txn_id"] for item in sent] == [
            "restart:7f1c0000-0000-4000-8000-000000000001"
        ]

    async def test_a_uuid_command_id_is_still_taken_by_reset_refused(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The room controls' command ids are uuid5 strings (`room_control_frame`).
        sent = TestTheRestartNotice._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}/agents/{agent_id}/reset-refused",
                json={
                    "room_id": "room-1",
                    "command_id": "5b8c0000-0000-5000-8000-000000000002",
                },
                headers=controller.headers,
            )
        assert response.status_code == 200, response.text
        assert [item["client_txn_id"] for item in sent] == [
            "reset-refused:5b8c0000-0000-5000-8000-000000000002"
        ]


class TestRestNotice:
    """The controller has Switch tell a room that background processes the
    agent left running were stopped when it went to rest.
    Core posts its own text, with the count only, under `rest:<key>`."""

    _recording = staticmethod(TestTheRestartNotice._recording)

    async def test_it_posts_cores_text_with_the_count_under_the_wakes_key(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/rest-notice",
                json={
                    "room_id": "room-1",
                    "thread_id": "$thread",
                    "key": "wake-1",
                    "stopped": 3,
                },
                headers=controller.headers,
            )
        assert response.status_code == 200, response.text
        assert response.json() == {"event_id": "$notice"}
        async with harness.session_factory() as db:
            audited = (
                (
                    await db.execute(
                        # Main audits the agent's registration too; only the
                        # notice is this test's.
                        select(AuditEvent).where(
                            AuditEvent.target_id == agent_id,
                            AuditEvent.action == "agent.rest_notice_posted",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert [(e.action, e.actor_user_id) for e in audited] == [
            ("agent.rest_notice_posted", None)
        ]
        assert sent == [
            {
                "agent_id": agent_id,
                "room_id": "room-1",
                "content": (
                    "When I went to rest, I stopped 3 background processes I'd left "
                    "running. Start them again if you still need them."
                ),
                "thread_id": "$thread",
                "client_txn_id": "rest:wake-1",
            }
        ]

    async def test_it_takes_no_text_and_no_count_out_of_bounds(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            path = (
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/rest-notice"
            )
            answers = [
                await client.post(
                    path,
                    json={"room_id": "room-1", "key": "k", "stopped": 1, **extra},
                    headers=controller.headers,
                )
                for extra in (
                    {"body": "anything"},
                    {"stopped": 0},
                    {"stopped": 1001},
                    {"stopped": "2"},
                    {"key": "wake 1"},
                    {"key": "wake/../1"},
                    {"key": "k" * 201},
                )
            ]
        assert [answer.status_code in (400, 422) for answer in answers] == [True] * 7
        assert sent == []

    async def test_a_retry_is_one_message_and_two_audit_rows_the_second_marked(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The keyed send returns the first notice's id for a retry.
        sent = self._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            for _ in range(2):
                response = await client.post(
                    f"/v1/management/controllers/{controller.controller_id}"
                    f"/agents/{agent_id}/rest-notice",
                    json={"room_id": "room-1", "key": "wake-1", "stopped": 1},
                    headers=controller.headers,
                )
                assert response.status_code == 200, response.text
        async with harness.session_factory() as db:
            audited = (
                (
                    await db.execute(
                        select(AuditEvent)
                        .where(
                            AuditEvent.target_id == agent_id,
                            AuditEvent.action == "agent.rest_notice_posted",
                        )
                        .order_by(AuditEvent.occurred_at)
                    )
                )
                .scalars()
                .all()
            )
        assert [event.details.get("deduplicated") for event in audited] == [None, True]
        assert {item["client_txn_id"] for item in sent} == {"rest:wake-1"}


class TestTheResetRefusedLine:
    """A `!reset` Switch relayed to a controller without announcing it,
    which the box had no session to take, is answered with Core's own
    "couldn't reset" line, keyed by the command."""

    async def test_it_posts_cores_text_as_the_agent_under_the_commands_key(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = TestTheRestartNotice._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            agent_id = await _placed_agent(harness, client, controller)
            response = await client.post(
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/reset-refused",
                json={"room_id": "room-1", "thread_id": "$t", "command_id": "c-1"},
                headers=controller.headers,
            )
            with_text = await client.post(
                f"/v1/management/controllers/{controller.controller_id}"
                f"/agents/{agent_id}/reset-refused",
                json={"room_id": "room-1", "command_id": "c-1", "body": "anything"},
                headers=controller.headers,
            )
        assert response.status_code == 200, response.text
        assert with_text.status_code in (400, 422), with_text.text
        assert sent == [
            {
                "agent_id": agent_id,
                "room_id": "room-1",
                "content": (
                    "I couldn't reset my session. Send the command again in a "
                    "minute, or ask my owner to restart me from Switch Console."
                ),
                "thread_id": "$t",
                "client_txn_id": "reset-refused:c-1",
            }
        ]

    async def test_it_refuses_an_agent_another_controller_runs(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = TestTheRestartNotice._recording(harness, monkeypatch)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            theirs = await enroll_console(harness, client, owner, name="other")
            agent_id = await _placed_agent(harness, client, theirs)
            mine = await enroll_daemon(harness, client, owner)
            response = await client.post(
                f"/v1/management/controllers/{mine.controller_id}"
                f"/agents/{agent_id}/reset-refused",
                json={"room_id": "room-1", "command_id": "c-1"},
                headers=mine.headers,
            )
        assert response.status_code == 404, response.text
        assert sent == []


class TestTheControllersOwnInfo:
    async def test_the_controller_renames_and_describes_itself(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner, name="laptop")
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            path = f"/v1/management/controllers/{controller.controller_id}"
            renamed = await client.patch(
                path,
                json={"name": " build box ", "description": " Under the desk "},
                headers=controller.headers,
            )
            cleared = await client.patch(
                path, json={"description": "  "}, headers=controller.headers
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert renamed.status_code == 200, renamed.text
        assert (renamed.json()["name"], renamed.json()["description"]) == (
            "build box",
            "Under the desk",
        )
        assert renamed.json()["state"] == "online"
        assert cleared.json()["name"] == "build box"
        assert cleared.json()["description"] is None
        [stored] = listed.json()
        assert (stored["name"], stored["description"]) == ("build box", None)
        binding = harness.protocol.connections.controllers.binding(
            created.json()["agent_id"]
        )
        assert binding is not None and binding.controller_name == "build box"

    async def test_the_owners_limits_hold_and_only_its_own_machine(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            mine = await enroll_console(harness, client, owner, name="mine")
            theirs = await enroll_console(harness, client, owner, name="theirs")
            path = f"/v1/management/controllers/{mine.controller_id}"
            refused = [
                await client.patch(path, json=body, headers=mine.headers)
                for body in (
                    {},
                    {"name": "   "},
                    {"name": None},
                    {"name": "x" * 201},
                    {"description": "x" * 501},
                )
            ]
            other = await client.patch(
                f"/v1/management/controllers/{theirs.controller_id}",
                json={"name": "taken"},
                headers=mine.headers,
            )
            anonymous = await client.patch(path, json={"name": "nobody"})
        assert [(r.status_code, r.json()["error"]["code"]) for r in refused] == [
            (422, "validation_error")
        ] * 5
        assert (other.status_code, other.json()["error"]["code"]) == (403, "forbidden")
        assert anonymous.status_code == 401


def test_bearer_helper() -> None:
    assert bearer("x") == {"Authorization": "Bearer x"}


def test_definition_helper_is_the_v1_shape() -> None:
    assert set(definition()) == {
        "provider",
        "model",
        "instructions",
        "auto_mode",
        "auto_approve",
        "directory",
        "isolation",
    }


class TestTheReleaseConsoleInstalls:
    """`GET /gateway/management/controller-release`: what Switch Console
    installs on an SSH host it sets up the standard way."""

    async def test_the_release_with_the_flag_on(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        harness = build_harness(
            session_factory,
            controller_release=_RELEASE,
            console_standard_host_install=True,
        )
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            answered = await client.get(
                "/gateway/management/controller-release", cookies=cookies_for(owner)
            )
            stranger = await client.get("/gateway/management/controller-release")
        assert answered.status_code == 200, answered.text
        assert answered.json() == {
            "controller_release": {
                "version": "0.31.0",
                "url": "https://example.com/switch-agent-controller-0.31.0.tgz",
                "sha256": "b" * 64,
            }
        }
        assert stranger.status_code == 401

    @pytest.mark.parametrize(
        ("flag", "release"),
        [(False, _RELEASE), (True, None)],
        ids=["flag off", "no release"],
    )
    async def test_none_with_the_flag_off_or_no_release(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        flag: bool,
        release: ControllerRelease | None,
    ) -> None:
        harness = build_harness(
            session_factory,
            controller_release=release,
            console_standard_host_install=flag,
        )
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            answered = await client.get(
                "/gateway/management/controller-release", cookies=cookies_for(owner)
            )
        assert answered.status_code == 200, answered.text
        assert answered.json() == {"controller_release": None}
