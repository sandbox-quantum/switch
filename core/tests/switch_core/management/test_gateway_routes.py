"""The owner's management routes on the gateway, end to end against Postgres.

Owner isolation (nobody sees or changes another person's controllers or
managed agents), the placement checks and their reason codes, adopting an
existing agent, partial updates, unmanaging, and revocation.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_icon import generated_icon_url, new_icon_url
from switch_core.connections.broker import Principal, ServiceError
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    AgentDefinition,
    Skill,
    Tenant,
    TenantMember,
    agent_user_skills,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.skill_store import SkillStore
from switch_core.gateway.auth import get_current_user
from switch_core.management.gateway_routes import box_router as gateway_box_router
from switch_core.management.gateway_routes import router as gateway_router
from switch_core.management.notifier import ASSIGNMENT_CHANGED, CREDENTIAL_REVOKED
from switch_core.providers.registry import agent_provider
from tests.switch_core.connections.github_seed import connect_github, grant_repository
from tests.switch_core.gateway.agent_route_harness import add_agent
from tests.switch_core.management.harness import (
    TEST_KEYRING,
    WORKSPACES_DIR,
    EnrolledController,
    Harness,
    add_member,
    build_harness,
    cookies_for,
    create_managed_agent,
    definition,
    enroll_console,
    ensure_connected,
    platform,
    provider,
    report_status,
    status_report,
)
from tests.switch_core.statement_counts import StatementCounts


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


class TestOwnerIsolation:
    async def test_another_users_controllers_and_agents_are_invisible(
        self, harness: Harness
    ) -> None:
        ada = await add_member(harness.session_factory, "ada")
        bob = await add_member(harness.session_factory, "bob")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, ada, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            bob_cookies = cookies_for(bob)

            controllers = await client.get(
                "/gateway/management/controllers", cookies=bob_cookies
            )
            agents = await client.get("/gateway/management/agents", cookies=bob_cookies)
            agent = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=bob_cookies
            )
            patched = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"desired_state": "stopped"},
                cookies=bob_cookies,
            )
            deleted = await client.delete(
                f"/gateway/management/agents/{agent_id}", cookies=bob_cookies
            )
            revoked = await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=bob_cookies,
            )
            operation = await client.post(
                "/gateway/management/operations",
                json={
                    "controller_id": controller.controller_id,
                    "kind": "provider.recheck",
                    "params": {"provider": "claude"},
                },
                cookies=bob_cookies,
            )
            operations = await client.get(
                "/gateway/management/operations",
                params={"controller_id": controller.controller_id},
                cookies=bob_cookies,
            )
            placed_on_ada = await create_managed_agent(
                client, bob, name="intruder", controller_id=controller.controller_id
            )
            still = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(ada)
            )

        assert controllers.json() == []
        assert agents.json() == []
        for response in (agent, patched, deleted, revoked, operation, operations):
            assert response.status_code == 404, response.text
            assert response.json()["error"]["code"] == "not_found"
        assert placed_on_ada.status_code == 404
        assert still.status_code == 200
        assert still.json()["desired_state"] == "running"
        assert still.json()["controller_state"] == "online"

    async def test_adopting_another_users_agent_is_not_found(
        self, harness: Harness
    ) -> None:
        ada = await add_member(harness.session_factory, "ada")
        bob = await add_member(harness.session_factory, "bob")
        async with harness.session_factory() as session:
            agent = await add_agent(session, name="adas-agent", owner_id=ada.id)
            await session.commit()
        async with harness.client() as client:
            response = await client.put(
                f"/gateway/management/agents/{agent.id}",
                json={
                    "controller_id": None,
                    "desired_state": "stopped",
                    "definition": definition(),
                },
                cookies=cookies_for(bob),
            )
        assert response.status_code == 404

    async def test_every_gateway_route_authenticates(self) -> None:
        def calls(dependant: object) -> list[object]:
            found = [dependant.call]  # type: ignore[attr-defined]
            for sub in dependant.dependencies:  # type: ignore[attr-defined]
                found.extend(calls(sub))
            return found

        routes = [
            r
            for r in [*gateway_router.routes, *gateway_box_router.routes]
            if hasattr(r, "dependant")
        ]
        assert len(routes) == 21
        for route in routes:
            assert get_current_user in calls(route.dependant), route.path  # type: ignore[attr-defined]

    async def test_without_a_cookie_the_gateway_refuses(self, harness: Harness) -> None:
        async with harness.client() as client:
            response = await client.get("/gateway/management/controllers")
        assert response.status_code == 401


class TestPlacement:
    async def _controller(self, harness: Harness, client, owner):
        return await enroll_console(harness, client, owner)

    async def test_a_controller_that_never_reported_is_offline(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await self._controller(harness, client, owner)
            response = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agents = await client.get(
                "/gateway/management/agents", cookies=cookies_for(owner)
            )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "controller_offline"
        # Refused before registering, so nothing is left behind.
        assert agents.json() == []
        async with harness.session_factory() as session:
            assert await AgentStore().get_by_name(session, "reviewer") is None

    async def test_a_stale_controller_is_offline(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await self._controller(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            # Three of the intervals an attached controller is told to report within.
            harness.clock.advance(seconds=3 * 600 + 1)
            response = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
        assert response.json()["error"]["code"] == "controller_offline"
        assert "not reported status recently" in response.json()["error"]["message"]

    async def test_an_attached_controller_is_current_without_a_report_a_minute(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await self._controller(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            harness.clock.advance(seconds=181)
            response = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
        assert response.status_code == 201, response.text

    async def test_a_revoked_controller_refuses(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await self._controller(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=cookies_for(owner),
            )
            response = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "controller_revoked"

    @pytest.mark.parametrize(
        ("providers", "code"),
        [
            ([], "provider_not_installed"),
            ([provider("codex")], "provider_not_installed"),
            ([provider("claude", installed=False)], "provider_not_installed"),
            ([provider("claude", auth="missing")], "provider_login_missing"),
            ([provider("claude", auth="expired")], "provider_login_expired"),
        ],
    )
    async def test_provider_refusals(
        self, harness: Harness, providers: list, code: str
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await self._controller(harness, client, owner)
            await report_status(client, controller, 1, providers=providers)
            response = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == code

    @pytest.mark.parametrize("auth", ["unknown", "unconfirmed", "something-new"])
    async def test_an_unknown_login_passes(self, harness: Harness, auth: str) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await self._controller(harness, client, owner)
            await report_status(
                client, controller, 1, providers=[provider("claude", auth=auth)]
            )
            response = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
        assert response.status_code == 201, response.text

    async def test_moving_and_starting_are_checked_but_stopping_is_not(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        cookies = cookies_for(owner)
        async with harness.client() as client:
            first = await enroll_console(harness, client, owner, "one")
            second = await enroll_console(harness, client, owner, "two")
            await report_status(client, first, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=first.controller_id
            )
            agent_id = created.json()["agent_id"]
            path = f"/gateway/management/agents/{agent_id}"

            move = await client.patch(
                path, json={"controller_id": second.controller_id}, cookies=cookies
            )
            harness.clock.advance(seconds=3 * 600 + 1)
            stop = await client.patch(
                path, json={"desired_state": "stopped"}, cookies=cookies
            )
            start = await client.patch(
                path, json={"desired_state": "running"}, cookies=cookies
            )
            unplace = await client.patch(
                path, json={"controller_id": None}, cookies=cookies
            )

        assert move.status_code == 409
        assert move.json()["error"]["code"] == "controller_offline"
        assert stop.status_code == 200, stop.text
        assert stop.json()["desired_state"] == "stopped"
        assert start.status_code == 409
        assert start.json()["error"]["code"] == "controller_offline"
        assert unplace.status_code == 200
        assert unplace.json()["controller_id"] is None
        assert unplace.json()["controller_state"] is None
        assert unplace.json()["controller_name"] is None


class TestManagedAgents:
    async def test_create_registers_an_owner_only_known_agent(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("codex")])
            response = await create_managed_agent(
                client,
                owner,
                name="builder",
                controller_id=controller.controller_id,
                definition_body=definition("codex", directory="/srv/example"),
            )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["revision"] == 1
        assert body["definition"]["provider"] == "codex"
        async with harness.session_factory() as session:
            agent = await AgentStore().get(session, body["agent_id"])
        assert agent is not None
        assert agent.owner_id == owner.id
        assert agent.addressing_policy is not None
        assert agent.metadata_["known_agent_type"] == "codex"
        assert agent.metadata_["known_agent_options"]["auto_session"] is True
        assert agent.metadata_["known_agent_options"]["repo_dir"] == "/srv/example"

    @pytest.mark.parametrize(
        ("provider_name", "auto_mode_sent", "expected"),
        [
            ("claude", None, True),
            ("opencode", None, False),
            ("opencode", True, True),
        ],
    )
    async def test_auto_mode_left_out_is_the_providers_default_for_a_new_agent(
        self,
        harness: Harness,
        provider_name: str,
        auto_mode_sent: bool | None,
        expected: bool,
    ) -> None:
        # OpenCode's auto mode reviews nothing before a command runs, so a new
        # OpenCode agent asks unless its owner turns auto mode on. None leaves
        # auto_mode out of the request.
        owner = await add_member(harness.session_factory, "ada")
        body = definition(provider_name)
        if auto_mode_sent is None:
            del body["auto_mode"]
        else:
            body["auto_mode"] = auto_mode_sent
        async with harness.client() as client:
            response = await create_managed_agent(
                client,
                owner,
                name="builder",
                controller_id=None,
                definition_body=body,
            )
        assert response.status_code == 201, response.text
        assert response.json()["definition"]["auto_mode"] is expected

    async def test_an_additional_provider_needs_its_flag_for_a_new_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        offered = build_harness(session_factory)
        owner = await add_member(session_factory, "ada")
        async with offered.client() as client:
            existing = await create_managed_agent(
                client,
                owner,
                name="gander",
                controller_id=None,
                definition_body=definition("goose"),
            )
        assert existing.status_code == 201, existing.text

        withheld = build_harness(session_factory, additional_agent_providers=False)
        async with withheld.client() as client:
            refused = await create_managed_agent(
                client,
                owner,
                name="goose-two",
                controller_id=None,
                definition_body=definition("goose"),
            )
            edited = await client.patch(
                f"/gateway/management/agents/{existing.json()['agent_id']}",
                json={"definition": definition("goose", instructions="Honk.")},
                cookies=cookies_for(owner),
            )
        assert refused.status_code == 422
        assert refused.json()["error"]["code"] == "validation_error"
        assert "additional_agent_providers" in refused.json()["error"]["message"]
        assert edited.status_code == 200, edited.text
        assert edited.json()["definition"]["instructions"] == "Honk."

    async def test_create_gives_the_generated_icon_unless_one_is_chosen(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            generated = await create_managed_agent(
                client, owner, name="scout", controller_id=None
            )
            chosen = await client.post(
                "/gateway/management/agents",
                json={
                    "name": "painter",
                    "description": "Paints",
                    "icon_url": "https://example.com/painter.png",
                    "controller_id": None,
                    "desired_state": "stopped",
                    "definition": definition(),
                },
                cookies=cookies_for(owner),
            )
            unsafe = await client.post(
                "/gateway/management/agents",
                json={
                    "name": "prober",
                    "description": "Probes",
                    "icon_url": "http://10.0.0.1/icon.png",
                    "controller_id": None,
                    "desired_state": "stopped",
                    "definition": definition(),
                },
                cookies=cookies_for(owner),
            )
        assert generated.status_code == 201, generated.text
        assert chosen.status_code == 201, chosen.text
        assert unsafe.status_code == 422
        async with harness.session_factory() as session:
            scout = await AgentStore().get(session, generated.json()["agent_id"])
            painter = await AgentStore().get(session, chosen.json()["agent_id"])
            prober = await AgentStore().get_by_name(session, "prober")
        assert scout is not None and scout.icon_url == new_icon_url("scout")
        assert painter is not None
        assert painter.icon_url == "https://example.com/painter.png"
        assert prober is None

    async def test_create_stores_no_generated_icon_when_third_party_avatars_are_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        harness = build_harness(session_factory, third_party_avatars=False)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            created = await create_managed_agent(
                client, owner, name="scout", controller_id=None
            )
        assert created.status_code == 201, created.text
        async with harness.session_factory() as session:
            scout = await AgentStore().get(session, created.json()["agent_id"])
        assert scout is not None and scout.icon_url is None

    async def test_create_drops_a_sent_avatar_service_icon_when_third_party_avatars_are_off(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Older Console builds send a DiceBear face when nobody picked one.
        Refused, they could create no agent at all; the agent gets none."""
        harness = build_harness(session_factory, third_party_avatars=False)
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            created = await client.post(
                "/gateway/management/agents",
                json={
                    "name": "painter",
                    "description": "Paints",
                    "icon_url": generated_icon_url("painter"),
                    "controller_id": None,
                    "desired_state": "stopped",
                    "definition": definition(),
                },
                cookies=cookies_for(owner),
            )
        assert created.status_code == 201, created.text
        async with harness.session_factory() as session:
            painter = await AgentStore().get(session, created.json()["agent_id"])
        assert painter is not None and painter.icon_url is None

    async def test_a_name_clash_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            first = await create_managed_agent(
                client, owner, name="reviewer", controller_id=None
            )
            second = await create_managed_agent(
                client, owner, name="reviewer", controller_id=None
            )
        assert first.status_code == 201
        assert second.status_code == 409
        assert second.json()["error"]["code"] == "validation_error"

    async def test_an_invalid_definition_is_refused(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            unknown_provider = await create_managed_agent(
                client,
                owner,
                name="reviewer",
                controller_id=None,
                definition_body=definition("gemini"),
            )
            extra_key = await create_managed_agent(
                client,
                owner,
                name="reviewer",
                controller_id=None,
                definition_body={**definition(), "skils": []},
            )
            too_long = await create_managed_agent(
                client,
                owner,
                name="reviewer",
                controller_id=None,
                definition_body=definition(instructions="x" * (32 * 1024 + 1)),
            )
        for response in (unknown_provider, extra_key, too_long):
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "validation_error"

    async def test_advanced_config_is_held_to_the_providers_schema(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            created = await create_managed_agent(
                client,
                owner,
                name="reviewer",
                controller_id=None,
                definition_body=definition(
                    advanced_config={"effort": "high", "tools": ["Read"]}
                ),
            )
            agent_id = created.json()["agent_id"]
            refused = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"definition": definition(advanced_config={"effort": "huge"})},
                cookies=cookies_for(owner),
            )
            view = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            cleared = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"definition": definition()},
                cookies=cookies_for(owner),
            )
        assert created.status_code == 201, created.text
        assert created.json()["definition"]["advanced_config"] == {
            "effort": "high",
            "tools": ["Read"],
        }
        assert refused.status_code == 422
        error = refused.json()["error"]
        assert error["code"] == "validation_error"
        assert "claude setting 'effort' must be one of" in error["message"]
        assert view.json()["definition"]["advanced_config"] == {
            "effort": "high",
            "tools": ["Read"],
        }
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["definition"]["advanced_config"] == {}
        assert cleared.json()["revision"] == 2

    async def test_the_advanced_config_schema_is_served(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            served = await client.get(
                "/gateway/management/advanced-config", cookies=cookies_for(owner)
            )
            anonymous = await client.get("/gateway/management/advanced-config")
        assert served.status_code == 200, served.text
        providers = served.json()["providers"]
        assert set(providers) == {
            "claude",
            "codex",
            "opencode",
            "cursor",
            "antigravity",
            "deepseek-harness",
            "pi",
            "copilot",
            "kiro",
            "mistral-vibe",
            "goose",
            "qwen",
            "droid",
            "cline",
            "junie",
            "hermes",
            "muse",
        }
        assert providers["cursor"] == {"fields": []}
        assert providers["kiro"] == {"fields": []}
        assert providers["droid"] == {"fields": []}
        effort = next(
            field for field in providers["claude"]["fields"] if field["key"] == "effort"
        )
        assert effort["options"][0] == {"value": "", "label": "Inherit"}
        assert anonymous.status_code == 401

    async def test_the_provider_list_is_served(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            served = await client.get(
                "/gateway/management/providers", cookies=cookies_for(owner)
            )
            advanced = await client.get(
                "/gateway/management/advanced-config", cookies=cookies_for(owner)
            )
            anonymous = await client.get("/gateway/management/providers")
        assert served.status_code == 200, served.text
        providers = served.json()["providers"]
        assert [provider["id"] for provider in providers] == [
            "claude",
            "codex",
            "opencode",
            "antigravity",
            "cursor",
            "deepseek-harness",
            "pi",
            "copilot",
            "kiro",
            "mistral-vibe",
            "goose",
            "qwen",
            "droid",
            "cline",
            "junie",
            "hermes",
            "muse",
        ]
        assert providers[0]["label"] == "Claude Code"
        assert providers[0]["supports_auto_mode"] is True
        assert providers[4] == {
            **providers[4],
            "id": "cursor",
            "supports_auto_mode": False,
        }
        for entry in providers:
            assert set(entry) == {
                "id",
                "label",
                "advanced_fields",
                "supports_auto_mode",
                "new_agent_auto_mode",
                "new_agent_auto_approve",
                "new_agent_auto_approve_on_cloud",
                "login_kinds",
                "browser_sign_in",
                "cloud",
                "local_sign_in",
                "model_key",
                "steers_mid_turn",
            }
            assert (
                entry["supports_auto_mode"]
                == agent_provider(entry["id"]).supports_auto_mode
            )
            assert (
                entry["advanced_fields"]
                == advanced.json()["providers"][entry["id"]]["fields"]
            )
        assert anonymous.status_code == 401

    async def test_adopting_an_existing_agent(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.session_factory() as session:
            agent = await add_agent(session, name="existing", owner_id=owner.id)
            await session.commit()
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            adopted = await client.put(
                f"/gateway/management/agents/{agent.id}",
                json={
                    "controller_id": controller.controller_id,
                    "desired_state": "running",
                    "definition": definition(directory="/srv/existing"),
                },
                cookies=cookies_for(owner),
            )
            again = await client.put(
                f"/gateway/management/agents/{agent.id}",
                json={
                    "controller_id": controller.controller_id,
                    "desired_state": "running",
                    "definition": definition(directory="/srv/existing"),
                },
                cookies=cookies_for(owner),
            )
            assignment = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/assignment",
                headers=controller.headers,
            )
        assert adopted.status_code == 200, adopted.text
        assert adopted.json()["revision"] == 1
        # An identical replace changes nothing and bumps nothing.
        assert again.json()["revision"] == 1
        assert assignment.json()["revision"] == 1
        [entry] = assignment.json()["agents"]
        assert entry["definition"]["directory"] == "/srv/existing"
        async with harness.session_factory() as session:
            refreshed = await AgentStore().get(session, agent.id)
        assert refreshed is not None
        assert refreshed.metadata_["known_agent_type"] == "claude-code"
        assert refreshed.integration_profile["connection_model"] == "auto_session"

    async def test_changing_provider_registers_the_new_known_type(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=None
            )
            agent_id = created.json()["agent_id"]
            response = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"definition": definition("codex")},
                cookies=cookies_for(owner),
            )
        assert response.status_code == 200, response.text
        async with harness.session_factory() as session:
            agent = await AgentStore().get(session, agent_id)
        assert agent is not None
        assert agent.metadata_["known_agent_type"] == (
            agent_provider("codex").known_agent_type
        )

    async def test_unmanaging_keeps_the_agent(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            deleted = await client.delete(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            gone = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            assignment = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/assignment",
                headers=controller.headers,
            )
        assert deleted.status_code == 200
        assert gone.status_code == 404
        assert assignment.json() == {"revision": 2, "agents": []}
        async with harness.session_factory() as session:
            assert await AgentStore().get(session, agent_id) is not None

    async def test_the_view_carries_the_agents_reported_status(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            entry = {
                "agent_id": agent_id,
                "applied_revision": 1,
                "process": "crashed",
                "attached": False,
                "sessions": {"active": 0, "ids": []},
                "restarts_10m": 2,
                "oom_kills": 1,
                "since": "2026-01-01T00:00:00Z",
                "reason": "out_of_memory",
            }
            await report_status(
                client, controller, 2, providers=[provider("claude")], agents=[entry]
            )
            view = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
        assert view.json()["status"] == {**entry, "directory": None}
        assert view.json()["controller_state"] == "online"

    async def test_the_view_says_why_the_agent_stopped(self, harness: Harness) -> None:
        """A fixed reason code and times, decided by Core from the status report."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            healthy = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            stopped = {
                "agent_id": agent_id,
                "applied_revision": 1,
                "process": "stopped",
                "attached": False,
                "sessions": {"active": 0, "ids": []},
                "restarts_10m": 0,
                "oom_kills": 1,
                "since": "2026-01-01T00:00:00Z",
                # What a box made before the memory guard went reports for an
                # agent it stopped: no longer a reason of its own.
                "reason": "out_of_memory",
                "detail": "a planted marker phrase the owner's agent wrote",
                "let_go": {"at": "2026-01-01T00:00:00Z", "reason": "timed_out"},
            }
            await report_status(
                client, controller, 2, providers=[provider("claude")], agents=[stopped]
            )
            listed = await client.get(
                "/gateway/management/agents", cookies=cookies_for(owner)
            )
        assert healthy.json()["stop_reason"] is None
        (entry,) = [a for a in listed.json() if a["agent_id"] == agent_id]
        assert entry["stop_reason"] == {
            "code": "waiting_too_long",
            "since": "2026-01-01T00:00:00+00:00",
            "reset_at": None,
        }
        assert "planted marker" not in str(
            entry["stop_reason"]
        )  # never the box's own text

    @pytest.mark.usefixtures("box_cluster_off")
    async def test_without_a_box_cluster_the_view_has_no_stop_reason(
        self, harness: Harness
    ) -> None:
        """A server with no box cluster, as production is today: a managed
        agent on a person's own computer reads as before, in the single view
        and the list, with no reason worked out."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            one = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            listed = await client.get(
                "/gateway/management/agents", cookies=cookies_for(owner)
            )
        assert one.status_code == 200, one.text
        assert "stop_reason" not in one.json()
        assert all("stop_reason" not in a for a in listed.json())

    async def test_busy_is_accepted_only_as_a_real_boolean(
        self, harness: Harness
    ) -> None:
        """Working versus idle; a box can't put anything else there."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            entry = _running(agent_id, session="active")
            entry["busy"] = True
            accepted = await report_status(
                client, controller, 2, providers=[provider("claude")], agents=[entry]
            )
            for bad in ("yes", 1, "true"):
                entry["busy"] = bad
                refused = await report_status(
                    client,
                    controller,
                    3,
                    providers=[provider("claude")],
                    agents=[entry],
                )
                assert refused.status_code == 422, bad
        assert accepted.status_code == 200, accepted.text

    async def test_a_let_go_is_waiting_too_long_and_only_its_fixed_shape_is_accepted(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            waiting = _running(agent_id, session="active")
            waiting["let_go"] = {"at": "2026-10-29T11:50:00Z", "reason": "timed_out"}
            accepted = await report_status(
                client, controller, 2, providers=[provider("claude")], agents=[waiting]
            )
            view = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
            for bad in (
                {"at": "2026-10-29T11:50:00Z", "reason": "the agent's own words"},
                {"at": "2026-10-29T11:50:00Z", "reason": "timed_out", "note": "x"},
                {"at": "x" * 41, "reason": "timed_out"},
            ):
                waiting["let_go"] = bad
                refused = await report_status(
                    client,
                    controller,
                    3,
                    providers=[provider("claude")],
                    agents=[waiting],
                )
                assert refused.status_code == 422, bad
        assert accepted.status_code == 200, accepted.text
        assert view.json()["stop_reason"]["code"] == "waiting_too_long"

    async def test_the_view_carries_where_the_agents_sessions_stand(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            reported = await report_status(
                client,
                controller,
                2,
                providers=[provider("claude")],
                agents=[_running(agent_id, session="parked")],
            )
            view = await client.get(
                f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
            )
        assert reported.status_code == 200, reported.text
        assert view.json()["status"]["session"] == "parked"

    async def test_a_session_state_outside_the_three_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            reported = await report_status(
                client,
                controller,
                2,
                providers=[provider("claude")],
                agents=[_running(agent_id, session="<b>hacked</b>")],
            )
        assert reported.status_code == 422

    async def test_a_report_naming_another_controllers_agent_sets_no_state_on_it(
        self, harness: Harness, caplog: pytest.LogCaptureFixture
    ) -> None:
        ada = await add_member(harness.session_factory, "ada")
        bob = await add_member(harness.session_factory, "bob")
        async with harness.client() as client:
            ada_box = await enroll_console(harness, client, ada)
            bob_box = await enroll_console(harness, client, bob)
            await report_status(client, ada_box, 1, providers=[provider("claude")])
            await report_status(client, bob_box, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, bob, name="bobs-agent", controller_id=bob_box.controller_id
            )
            bobs_agent = created.json()["agent_id"]
            # Ada's box claims to speak for Bob's agent.
            reported = await report_status(
                client,
                ada_box,
                2,
                providers=[provider("claude")],
                agents=[_running(bobs_agent, session="active")],
            )
            view = await client.get(
                f"/gateway/management/agents/{bobs_agent}", cookies=cookies_for(bob)
            )
        assert reported.status_code == 200, reported.text
        assert view.json()["status"] is None
        async with harness.session_factory() as session:
            row = await session.get(AgentController, ada_box.controller_id)
        assert row is not None and row.status is not None
        assert all("session" not in entry for entry in row.status["agents"])
        assert any(
            r.levelname == "WARNING" and bobs_agent in r.getMessage()
            for r in caplog.records
        )


async def report_machine(
    client: httpx.AsyncClient,
    controller: EnrolledController,
    seq: int,
    *,
    workspaces_dir: str | None,
) -> None:
    """A status report naming `workspaces_dir`, or one from a controller
    that predates the field when it is None."""
    report = status_report(seq, providers=[provider("claude")], agents=[])
    if workspaces_dir is None:
        del report["machine"]["workspaces_dir"]
    else:
        report["machine"]["workspaces_dir"] = workspaces_dir
    await ensure_connected(client, controller)
    response = await client.put(
        f"/v1/management/controllers/{controller.controller_id}/status",
        json=report,
        headers=controller.headers,
    )
    assert response.status_code == 200, response.text


class TestTheWorkingDirectory:
    async def test_create_names_the_machines_workspace_for_the_agent(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            chosen = await create_managed_agent(
                client,
                owner,
                name="writer",
                controller_id=controller.controller_id,
                definition_body=definition(directory="/srv/writer"),
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
            assignment = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/assignment",
                headers=controller.headers,
            )
        assert created.status_code == 201, created.text
        assert created.json()["definition"]["directory"] == f"{WORKSPACES_DIR}/reviewer"
        assert chosen.json()["definition"]["directory"] == "/srv/writer"
        assert listed.json()[0]["workspaces_dir"] == WORKSPACES_DIR
        directories = {
            entry["definition"]["name"]: entry["definition"]["directory"]
            for entry in assignment.json()["agents"]
        }
        assert directories == {
            "reviewer": f"{WORKSPACES_DIR}/reviewer",
            "writer": "/srv/writer",
        }

    async def test_an_update_or_a_move_names_the_target_machines_workspace(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        cookies = cookies_for(owner)
        async with harness.client() as client:
            first = await enroll_console(harness, client, owner, "one")
            second = await enroll_console(harness, client, owner, "two")
            await report_machine(client, first, 1, workspaces_dir="/one/workspaces")
            await report_machine(client, second, 1, workspaces_dir="/two/workspaces")
            created = await create_managed_agent(
                client,
                owner,
                name="reviewer",
                controller_id=first.controller_id,
                definition_body=definition(directory="/srv/reviewer"),
            )
            path = f"/gateway/management/agents/{created.json()['agent_id']}"
            cleared = await client.patch(
                path, json={"definition": definition(directory=None)}, cookies=cookies
            )
            moved = await client.patch(
                path, json={"controller_id": second.controller_id}, cookies=cookies
            )
            kept = await client.put(
                path,
                json={
                    "controller_id": first.controller_id,
                    "desired_state": "running",
                    "definition": definition(directory="/srv/kept"),
                },
                cookies=cookies,
            )
        assert created.json()["definition"]["directory"] == "/srv/reviewer"
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["definition"]["directory"] == "/one/workspaces/reviewer"
        assert moved.status_code == 200, moved.text
        assert moved.json()["definition"]["directory"] == "/two/workspaces/reviewer"
        assert kept.json()["definition"]["directory"] == "/srv/kept"

    async def test_a_directory_that_is_no_place_to_work_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        cookies = cookies_for(owner)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            climbing = await create_managed_agent(
                client,
                owner,
                name="climber",
                controller_id=controller.controller_id,
                definition_body=definition(directory="../../etc"),
            )
            traversal_name = await create_managed_agent(
                client,
                owner,
                name="../../etc",
                controller_id=controller.controller_id,
            )
            absolute_name = await create_managed_agent(
                client,
                owner,
                name="/root/.ssh",
                controller_id=controller.controller_id,
            )
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            path = f"/gateway/management/agents/{created.json()['agent_id']}"
            relative = await client.patch(
                path, json={"definition": definition(directory="work")}, cookies=cookies
            )
            with_nul = await client.patch(
                path,
                json={"definition": definition(directory="/srv/a\x00b")},
                cookies=cookies,
            )
            kept = await client.get(path, cookies=cookies)
        for refused in (climbing, traversal_name, absolute_name, relative, with_nul):
            assert refused.status_code == 422, refused.text
            assert refused.json()["error"]["code"] == "validation_error"
            assert "directory" in refused.json()["error"]["message"]
        assert kept.json()["definition"]["directory"] == f"{WORKSPACES_DIR}/reviewer"

    async def test_a_stored_directory_that_breaks_the_rules_is_reported(
        self, harness: Harness
    ) -> None:
        """One stored before directories were checked is refused with what is
        wrong with it when the agent is next changed, not with a server error."""
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            async with harness.session_factory() as session:
                row = (
                    await session.execute(
                        select(AgentDefinition).where(
                            AgentDefinition.agent_id == agent_id
                        )
                    )
                ).scalar_one()
                row.definition = {**row.definition, "directory": "/srv/../etc"}
                await session.commit()
            stopped = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"desired_state": "stopped"},
                cookies=cookies_for(owner),
            )
        assert stopped.status_code == 422, stopped.text
        assert "'..' segment" in stopped.json()["error"]["message"]

    async def test_a_controller_that_has_not_said_leaves_it_null(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_machine(client, controller, 1, workspaces_dir=None)
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            unplaced = await create_managed_agent(
                client, owner, name="spare", controller_id=None
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert created.status_code == 201, created.text
        assert created.json()["definition"]["directory"] is None
        assert unplaced.json()["definition"]["directory"] is None
        assert listed.json()[0]["workspaces_dir"] is None

    async def test_the_status_carries_where_the_agent_runs(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            await report_status(
                client,
                controller,
                2,
                providers=[provider("claude")],
                agents=[
                    {
                        "agent_id": agent_id,
                        "applied_revision": 1,
                        "process": "running",
                        "attached": True,
                        "sessions": {"active": 0, "ids": []},
                        "restarts_10m": 0,
                        "oom_kills": 0,
                        "directory": f"{WORKSPACES_DIR}/reviewer",
                        "since": "2026-01-01T00:00:00Z",
                    }
                ],
            )
            listed = await client.get(
                "/gateway/management/agents", cookies=cookies_for(owner)
            )
        [view] = listed.json()
        assert view["status"]["directory"] == f"{WORKSPACES_DIR}/reviewer"


class TestRevocation:
    async def test_revoking_nudges_takes_its_agents_off_and_refuses_the_token(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            subscription = harness.management.service.notifier.subscribe(
                controller.controller_id
            )
            revoked = await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=cookies_for(owner),
            )
            again = await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=cookies_for(owner),
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
            agents = await client.get(
                "/gateway/management/agents", cookies=cookies_for(owner)
            )
            refused = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/assignment",
                headers=controller.headers,
            )
        assert revoked.status_code == 200
        assert again.status_code == 200
        assert [event for event, _ in subscription.drain()] == [CREDENTIAL_REVOKED]
        assert listed.json()[0]["state"] == "revoked"
        assert listed.json()[0]["revoked_at"] is not None
        # The agent stays managed, as it was, and placed nowhere until its
        # owner places it again; the workspace its device made for it goes.
        [agent] = agents.json()
        assert agent["agent_id"] == created.json()["agent_id"]
        assert agent["controller_id"] is None
        assert agent["controller_state"] is None
        assert agent["desired_state"] == created.json()["desired_state"]
        assert created.json()["definition"]["directory"] == f"{WORKSPACES_DIR}/reviewer"
        assert agent["definition"]["directory"] is None
        assert refused.status_code == 401
        assert refused.json()["error"]["code"] == "controller_revoked"

    @pytest.mark.parametrize("change", ["revoke", "move", "unmanage"])
    async def test_a_controller_change_revokes_its_service_tokens(
        self, harness: Harness, change: str
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            async with harness.session_factory() as session:
                await connect_github(session, owner.id, TEST_KEYRING)
                await grant_repository(session, agent_id, owner.id)
                await session.commit()
            async with harness.session_factory() as session:
                token = await harness.broker.issue(
                    session,
                    agent_id,
                    Principal.controller(controller.controller_id, owner.id),
                    "github",
                )
            if change == "revoke":
                response = await client.delete(
                    f"/gateway/management/controllers/{controller.controller_id}",
                    cookies=cookies_for(owner),
                )
            elif change == "move":
                response = await client.patch(
                    f"/gateway/management/agents/{agent_id}",
                    json={"controller_id": None},
                    cookies=cookies_for(owner),
                )
            else:
                response = await client.delete(
                    f"/gateway/management/agents/{agent_id}",
                    cookies=cookies_for(owner),
                )
        assert response.status_code == 200, response.text
        assert harness.vendor.revoked == [token.token]

    async def test_a_controller_revoked_while_a_token_is_issued_takes_it_back(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
        async with harness.session_factory() as session:
            await connect_github(session, owner.id, TEST_KEYRING)
            await grant_repository(session, agent_id, owner.id)
            await session.commit()

        async def revoke() -> None:
            async with harness.session_factory() as session:
                await session.execute(
                    update(AgentController)
                    .where(AgentController.id == controller.controller_id)
                    .values(revoked_at=datetime.now(UTC))
                )
                await session.commit()

        harness.vendor.during_issue = revoke
        async with harness.session_factory() as session:
            with pytest.raises(ServiceError) as refused:
                await harness.broker.issue(
                    session,
                    agent_id,
                    Principal.controller(controller.controller_id, owner.id),
                    "github",
                )
        assert refused.value.code == "forbidden"
        assert harness.vendor.revoked == [harness.vendor.issued[0][1]]

    async def test_a_change_that_keeps_the_controller_keeps_its_tokens(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            async with harness.session_factory() as session:
                await connect_github(session, owner.id, TEST_KEYRING)
                await grant_repository(session, agent_id, owner.id)
                await session.commit()
            async with harness.session_factory() as session:
                await harness.broker.issue(
                    session,
                    agent_id,
                    Principal.controller(controller.controller_id, owner.id),
                    "github",
                )
            response = await client.patch(
                f"/gateway/management/agents/{agent_id}",
                json={"desired_state": "stopped"},
                cookies=cookies_for(owner),
            )
        assert response.status_code == 200, response.text
        assert harness.vendor.revoked == []

    async def test_a_change_nudges_the_controller(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            subscription = harness.management.service.notifier.subscribe(
                controller.controller_id
            )
            await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
        assert subscription.drain() == [(ASSIGNMENT_CHANGED, {"revision": 1})]


class TestDeletingAManagedAgentThroughCore:
    async def test_the_controller_is_bumped_and_nudged(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, owner, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]
            subscription = harness.management.service.notifier.subscribe(
                controller.controller_id
            )
            await harness.protocol.delete_agent(agent_id=agent_id)
            assignment = await client.get(
                f"/v1/management/controllers/{controller.controller_id}/assignment",
                headers={**controller.headers, "If-None-Match": '"1"'},
            )
        assert subscription.drain() == [(ASSIGNMENT_CHANGED, {"revision": 2})]
        assert assignment.status_code == 200
        assert assignment.json() == {"revision": 2, "agents": []}


class TestMachineNameAndDescription:
    async def test_console_enrollment_takes_an_optional_description(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            described = await client.post(
                "/gateway/management/controllers",
                json={
                    "name": "  laptop  ",
                    "description": "  My work laptop ",
                    "kind": "console",
                    "platform": platform(),
                    "version": "0.1.0",
                },
                cookies=cookies_for(owner),
            )
            await enroll_console(harness, client, owner, name="desktop")
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert described.status_code == 201, described.text
        by_name = {c["name"]: c for c in listed.json()}
        assert by_name["laptop"]["description"] == "My work laptop"
        assert by_name["desktop"]["description"] is None

    async def test_the_owner_renames_and_describes_a_machine(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner, name="laptop")
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client,
                owner,
                name="reviewer",
                controller_id=controller.controller_id,
            )
            agent_id = created.json()["agent_id"]
            path = f"/gateway/management/controllers/{controller.controller_id}"
            renamed = await client.patch(
                path,
                json={"name": " build box ", "description": "Under the desk"},
                cookies=cookies_for(owner),
            )
            name_only = await client.patch(
                path, json={"name": "build-box"}, cookies=cookies_for(owner)
            )
            cleared = await client.patch(
                path, json={"description": None}, cookies=cookies_for(owner)
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )

        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "build box"
        assert renamed.json()["description"] == "Under the desk"
        assert renamed.json()["state"] == "online"
        assert name_only.json()["description"] == "Under the desk"
        assert cleared.json()["name"] == "build-box"
        assert cleared.json()["description"] is None
        [stored] = listed.json()
        assert (stored["name"], stored["description"]) == ("build-box", None)
        binding = harness.protocol.connections.controllers.binding(agent_id)
        assert binding is not None
        assert binding.controller_name == "build-box"

    async def test_another_users_machine_is_not_found(self, harness: Harness) -> None:
        ada = await add_member(harness.session_factory, "ada")
        bob = await add_member(harness.session_factory, "bob")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada, name="laptop")
            response = await client.patch(
                f"/gateway/management/controllers/{controller.controller_id}",
                json={"name": "mine now"},
                cookies=cookies_for(bob),
            )
            missing = await client.patch(
                "/gateway/management/controllers/no-such-controller",
                json={"name": "mine now"},
                cookies=cookies_for(bob),
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(ada)
            )
        assert response.status_code == 404
        assert response.json() == missing.json()
        assert listed.json()[0]["name"] == "laptop"

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"name": ""},
            {"name": "   "},
            {"name": None},
            {"name": "x" * 201},
            {"description": "x" * 501},
            {"platform": "linux"},
        ],
    )
    async def test_an_invalid_change_is_refused(
        self, harness: Harness, body: dict
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner, name="laptop")
            response = await client.patch(
                f"/gateway/management/controllers/{controller.controller_id}",
                json=body,
                cookies=cookies_for(owner),
            )
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_error"
        assert listed.json()[0]["name"] == "laptop"


def _running(agent_id: str, *, session: str) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "applied_revision": 1,
        "process": "running",
        "attached": True,
        "sessions": {"active": 1, "ids": ["s1"]},
        "session": session,
        "restarts_10m": 0,
        "oom_kills": 0,
        "since": "2026-01-01T00:00:00Z",
    }


class TestWhatTheOwnerMayDo:
    async def test_each_machine_and_managed_agent_says_what_its_owner_may_do(
        self, harness: Harness
    ) -> None:
        ada = await add_member(harness.session_factory, "ada")
        cookies = cookies_for(ada)
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada)
            await report_status(client, controller, 1, providers=[provider("claude")])
            created = await create_managed_agent(
                client, ada, name="reviewer", controller_id=controller.controller_id
            )
            agent_id = created.json()["agent_id"]

            [machine] = (
                await client.get("/gateway/management/controllers", cookies=cookies)
            ).json()
            [listed] = (
                await client.get("/gateway/management/agents", cookies=cookies)
            ).json()
            single = (
                await client.get(
                    f"/gateway/management/agents/{agent_id}", cookies=cookies
                )
            ).json()
            await client.delete(
                f"/gateway/management/controllers/{controller.controller_id}",
                cookies=cookies,
            )
            [revoked] = (
                await client.get("/gateway/management/controllers", cookies=cookies)
            ).json()

        assert (created.json()["can_edit"], created.json()["can_delete"]) == (
            True,
            True,
        )
        assert (machine["can_edit"], machine["can_remove"]) == (True, True)
        assert (listed["can_edit"], listed["can_delete"]) == (True, True)
        assert (single["can_edit"], single["can_delete"]) == (True, True)
        # Still the caller's to rename and remove: removing it again does
        # nothing, which its `revoked_at` says.
        assert revoked["revoked_at"] is not None
        assert (revoked["can_edit"], revoked["can_remove"]) == (True, True)


class TestControllerRestart:
    """A restart of the controller process, queued like a provider recheck and
    only ever for the asking person's own controller in the workspace asked in."""

    @staticmethod
    async def _ask(
        client: httpx.AsyncClient, cookies: dict[str, str], controller_id: str, **extra
    ) -> httpx.Response:
        return await client.post(
            "/gateway/management/operations",
            json={
                "controller_id": controller_id,
                "kind": "controller.restart",
                **extra,
            },
            cookies=cookies,
        )

    async def test_the_owner_queues_a_restart_for_their_controller(
        self, harness: Harness
    ) -> None:
        ada = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada)
            asked = await self._ask(client, cookies_for(ada), controller.controller_id)
        assert asked.status_code in (200, 201), asked.text
        assert asked.json()["kind"] == "controller.restart"
        assert asked.json()["agent_id"] is None

    async def test_another_users_controller_is_not_found(
        self, harness: Harness
    ) -> None:
        ada = await add_member(harness.session_factory, "ada")
        bob = await add_member(harness.session_factory, "bob")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada)
            asked = await self._ask(client, cookies_for(bob), controller.controller_id)
        assert asked.status_code == 404, asked.text

    async def test_a_controller_in_another_workspace_is_not_found(
        self, harness: Harness
    ) -> None:
        other = f"tenant-{uuid.uuid4().hex[:8]}"
        async with harness.session_factory() as session:
            session.add(
                Tenant(id=other, slug=other, name="Lab", organization_id=TENANT_ZERO_ID)
            )
            await session.commit()
        ada = await add_member(harness.session_factory, "ada")
        async with harness.session_factory() as session:
            session.add(TenantMember(tenant_id=other, user_id=ada.id, role="member"))
            await session.commit()
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada, tenant_id=other)
            asked = await self._ask(client, cookies_for(ada), controller.controller_id)
        assert asked.status_code == 404, asked.text

    async def test_an_unknown_controller_is_not_found(self, harness: Harness) -> None:
        ada = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            asked = await self._ask(client, cookies_for(ada), "no-such-controller")
        assert asked.status_code == 404, asked.text

    async def test_it_takes_no_agent_and_no_params(self, harness: Harness) -> None:
        ada = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            controller = await enroll_console(harness, client, ada)
            with_params = await self._ask(
                client, cookies_for(ada), controller.controller_id, params={"x": 1}
            )
        assert with_params.status_code == 422, with_params.text


def _running_entry(agent_id: str) -> dict[str, Any]:
    """A running agent's status entry, as the fixture reports one."""
    return status_report(1)["agents"][0] | {"agent_id": agent_id, "attached": True}


class TestWhatTheAgentsDeviceSaysOfItsSkills:
    """A managed agent's `skills_note`: what its device says of its skills as a
    whole, served with its status, so it shows with no Library skill attached."""

    async def _report(
        self,
        client: httpx.AsyncClient,
        controller: EnrolledController,
        seq: int,
        features: list[str],
        agents: list[dict[str, Any]] | None = None,
    ) -> None:
        await ensure_connected(client, controller)
        report = status_report(seq, providers=[provider("claude")], agents=agents)
        report["controller"]["features"] = features
        response = await client.put(
            f"/v1/management/controllers/{controller.controller_id}/status",
            json=report,
            headers=controller.headers,
        )
        assert response.status_code == 200, response.text

    async def test_each_agent_level_note_with_no_skill_attached(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        pieces = ["skills.isolated", "skills.pieces"]
        howto = {"name": "switch-howto", "content": "# How to\n"}
        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await self._report(client, controller, 1, pieces)
            created = await create_managed_agent(
                client,
                owner,
                name="buddy",
                controller_id=controller.controller_id,
                definition_body=definition(skills=[howto]),
            )
            assert created.status_code == 201, created.text
            agent_id = created.json()["agent_id"]

            async def note(seq: int, features: list[str], **entry: Any) -> Any:
                await self._report(
                    client,
                    controller,
                    seq,
                    features,
                    [_running_entry(agent_id) | entry],
                )
                response = await client.get(
                    f"/gateway/management/agents/{agent_id}", cookies=cookies_for(owner)
                )
                return response.json()["skills_note"]

            def built_in(code: str) -> dict[str, Any]:
                return {"skills_problem": [{"code": code, "names": ["switch-howto"]}]}

            assert await note(2, pieces) is None
            assert (
                await note(3, pieces, reason="config_too_large") == "config_too_large"
            )
            assert (
                await note(
                    4, pieces, skills_problem=[{"code": "write_failed", "names": []}]
                )
                == "skills_retrying"
            )
            assert (
                await note(5, pieces, **built_in("fetch_failed"))
                == "built_in_not_loaded"
            )
            assert (
                await note(6, pieces, **built_in("too_large"))
                == "built_in_needs_update"
            )
            assert (
                await note(7, pieces, **built_in("host_outdated"))
                == "built_in_after_restart"
            )
            # Worded by what the device says is largest.
            assert (
                await note(
                    8,
                    pieces,
                    reason="config_too_large",
                    config_too_large_part="instructions",
                )
                == "config_too_large_instructions"
            )
            # A controller that takes no Library skills says nothing of them.
            assert await note(9, [], reason="config_too_large") is None

    @pytest.mark.parametrize("skills_on", [True, False])
    async def test_an_older_controller_with_a_large_set_is_told_to_update(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
        skills_on: bool,
    ) -> None:
        harness = build_harness(session_factory, skills=skills_on)
        owner = await add_member(harness.session_factory, "ada")
        inline_only = ["skills.isolated"]
        # Built-in skills carried inline, counted with their files.
        big = [
            {
                "name": f"big-{at}",
                "content": "# Big\n" + "x" * 60_000,
                "files": {f"ref/{part}.md": "y" * 62_000 for part in range(3)},
            }
            for at in range(2)
        ]

        async def attach_library(agent_id: str, count: int) -> None:
            async with harness.session_factory() as session:
                for _ in range(count):
                    skill = Skill(
                        slug=f"lib-{uuid.uuid4().hex[:8]}",
                        title="Lib",
                        description="d",
                        owner_id=owner.id,
                    )
                    await SkillStore().create_with_files(
                        session,
                        skill,
                        content="# Lib\n" + "x" * 60_000,
                        files={f"ref/{p}.md": "y" * 62_000 for p in range(3)},
                    )
                    await session.execute(
                        insert(agent_user_skills).values(
                            tenant_id=TENANT_ZERO_ID,
                            agent_id=agent_id,
                            skill_id=skill.id,
                        )
                    )
                await session.commit()

        async with harness.client() as client:
            controller = await enroll_console(harness, client, owner)
            await self._report(client, controller, 1, inline_only)
            views = {}
            for name, skills in [("small", big[:1]), ("large", big[:1])]:
                created = await create_managed_agent(
                    client,
                    owner,
                    name=name,
                    controller_id=controller.controller_id,
                    definition_body=definition(skills=skills),
                )
                assert created.status_code == 201, created.text
                views[name] = created.json()["agent_id"]
            # The large one's Library skills: sent inline only with skills on.
            await attach_library(views["large"], 3)
            await self._report(client, controller, 2, inline_only)

            async def listed() -> dict[str, Any]:
                response = await client.get(
                    "/gateway/management/agents", cookies=cookies_for(owner)
                )
                assert response.status_code == 200, response.text
                return {view["name"]: view["skills_note"] for view in response.json()}

            with statement_counts.scope("two agents") as few:
                notes = await listed()
            # More agents with Library skills on the same older controller:
            # the list runs no more statements for them.
            for at in range(3):
                created = await create_managed_agent(
                    client,
                    owner,
                    name=f"more-{at}",
                    controller_id=controller.controller_id,
                    definition_body=definition(),
                )
                assert created.status_code == 201, created.text
                await attach_library(created.json()["agent_id"], 1)
            with statement_counts.scope("five agents") as many:
                await listed()
        assert notes == {
            "small": None,
            "large": "controller_outdated" if skills_on else None,
        }
        assert many.count == few.count, (few.statements, many.statements)
