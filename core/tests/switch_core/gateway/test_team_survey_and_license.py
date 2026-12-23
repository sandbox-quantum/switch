"""The team survey and the license acceptance, kept on the person, end to end.

Real HTTP against real Postgres, read back through a session that shares
nothing with the request's, as `test_change_password.py` does: a write that
was never committed cannot pass.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import User
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import license_acceptance, team_survey
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.license_acceptance import router as license_router
from switch_core.gateway.team_survey import router as team_survey_router
from switch_core.keys import Keyring
from tests.telemetry_records import recording_telemetry

_SECRET = "unit-test-jwt-key-unit-test-jwt-key-unit-test"  # gitleaks:allow
_KEYRING = Keyring.parse("test:" + _SECRET, legacy_secret=None)
_USER_STORE = UserStore()
_REPO = Path(__file__).resolve().parents[4]

_ANSWERS = {
    "company_size": "11-50",
    "role": "Platform / DevOps",
    "use_cases": ["Coding agents for my team", "Internal tools"],
}


def _app(session_factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(team_survey_router)
    app.include_router(license_router)
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: _USER_STORE
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_tenant_choice_enabled=False,
        hosted_agents_enabled=False,
    )
    app.state.hosted_controller_settings = None
    return app


async def _seed_user(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        user = User(
            name="Ada", email=f"{secrets.token_hex(4)}@example.invalid", role="user"
        )
        await _USER_STORE.create(session, user)
        await session.commit()
        return user.id


async def _stored(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> User:
    async with session_factory() as session:
        user = await _USER_STORE.get(session, user_id)
        assert user is not None
        return user


def _client(app: FastAPI, user_id: str | None) -> httpx.AsyncClient:
    cookies = {}
    if user_id is not None:
        cookies["switch_auth"] = create_jwt(
            user_id,
            "ada@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
    )


class TestTeamSurvey:
    async def test_offers_the_choices_and_no_answers_before_any(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        async with _client(_app(session_factory), user_id) as client:
            response = await client.get("/auth/me/team-survey")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["answers"] is None
        assert body["answered_at"] is None
        assert body["choices"]["company_size"] == [
            "1-10",
            "11-50",
            "51-200",
            "201-1,000",
            "1,000+",
        ]
        assert "Security / Compliance" in body["choices"]["role"]
        assert set(body["choices"]) == {
            "company_size",
            "role",
            "use_cases",
            "heard_from",
        }
        assert "An AI assistant" in body["choices"]["heard_from"]
        assert "Agents in Slack or Teams" in body["choices"]["use_cases"]

    async def test_asks_only_someone_who_created_an_organization(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        app = _app(session_factory)
        async with _client(app, user_id) as client:
            joined = (await client.get("/auth/me/team-survey")).json()
        assert joined["asked"] is False

        async with session_factory() as session:
            user = await _USER_STORE.get(session, user_id)
            assert user is not None
            user.organizations_created = 1
            await session.commit()
        async with _client(app, user_id) as client:
            created = (await client.get("/auth/me/team-survey")).json()
        assert created["asked"] is True

    async def test_keeps_the_answers_on_the_person(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        app = _app(session_factory)
        async with _client(app, user_id) as client:
            saved = await client.put("/auth/me/team-survey", json=_ANSWERS)
        assert saved.status_code == 200, saved.text

        stored = await _stored(session_factory, user_id)
        assert stored.team_survey == {**_ANSWERS, "heard_from": None}
        assert stored.team_survey_answered_at is not None

        async with _client(app, user_id) as client:
            read = (await client.get("/auth/me/team-survey")).json()
        assert read["answers"] == {**_ANSWERS, "heard_from": None}
        assert read["answered_at"] is not None

    async def test_reports_the_answers_as_slugs_of_the_choices(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service, sink = recording_telemetry()
        monkeypatch.setattr(team_survey, "current_telemetry", lambda: service)
        user_id = await _seed_user(session_factory)
        async with _client(_app(session_factory), user_id) as client:
            saved = await client.put("/auth/me/team-survey", json=_ANSWERS)
        assert saved.status_code == 200, saved.text

        assert sink.events("team_survey_answered") == [
            {
                "company_size": "11_50",
                "role": "platform_devops",
                "use_coding_agents": True,
                "use_agents_in_chat": False,
                "use_automating_workflows": False,
                "use_support_triage": False,
                "use_internal_tools": True,
                "use_other": False,
                "heard_from": "none",
            }
        ]
        assert sink.sent[0].identity["user_id"]

    async def test_reports_where_they_heard_of_switch(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service, sink = recording_telemetry()
        monkeypatch.setattr(team_survey, "current_telemetry", lambda: service)
        user_id = await _seed_user(session_factory)
        async with _client(_app(session_factory), user_id) as client:
            saved = await client.put(
                "/auth/me/team-survey",
                json={**_ANSWERS, "heard_from": "A colleague or friend"},
            )
            refused = await client.put(
                "/auth/me/team-survey", json={**_ANSWERS, "heard_from": "my cousin"}
            )
        assert saved.status_code == 200, saved.text
        assert refused.status_code == 422
        assert sink.events("team_survey_answered")[0]["heard_from"] == "colleague"

    def test_every_choice_has_its_own_slug(self) -> None:
        assert team_survey.COMPANY_SIZE_SLUGS == {
            "1-10": "1_10",
            "11-50": "11_50",
            "51-200": "51_200",
            "201-1,000": "201_1000",
            "1,000+": "1000_plus",
        }
        assert team_survey.ROLE_SLUGS == {
            "AI / ML Engineer": "ai_ml_engineer",
            "Platform / DevOps": "platform_devops",
            "Engineering Leader": "engineering_leader",
            "Security / Compliance": "security_compliance",
            "Other": "other",
        }
        assert team_survey.USE_CASE_SLUGS == {
            "Coding agents for my team": "coding_agents",
            "Agents in Slack or Teams": "agents_in_chat",
            "Automating workflows": "automating_workflows",
            "Support and triage": "support_triage",
            "Internal tools": "internal_tools",
            "Other": "other",
        }

    async def test_reads_back_answers_given_to_a_question_since_retired(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        async with session_factory() as session:
            user = await _USER_STORE.get(session, user_id)
            assert user is not None
            await _USER_STORE.record_team_survey(
                session, user, {**_ANSWERS, "agent_count": "6-20"}
            )
            await session.commit()
        async with _client(_app(session_factory), user_id) as client:
            read = await client.get("/auth/me/team-survey")
        assert read.status_code == 200, read.text
        assert read.json()["answers"] == {**_ANSWERS, "heard_from": None}

    async def test_refuses_an_answer_that_is_not_a_choice_and_keeps_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        refused = [
            {**_ANSWERS, "company_size": "5000"},
            {**_ANSWERS, "role": "Astronaut"},
            {**_ANSWERS, "use_cases": []},
            {**_ANSWERS, "use_cases": ["Mining"]},
            {**_ANSWERS, "use_cases": ["Internal tools", "Internal tools"]},
            {key: value for key, value in _ANSWERS.items() if key != "role"},
        ]
        async with _client(_app(session_factory), user_id) as client:
            for body in refused:
                response = await client.put("/auth/me/team-survey", json=body)
                assert response.status_code == 422, body
        assert (await _stored(session_factory, user_id)).team_survey is None

    async def test_refuses_a_caller_who_is_not_signed_in(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with _client(_app(session_factory), None) as client:
            assert (await client.get("/auth/me/team-survey")).status_code == 401
            put = await client.put("/auth/me/team-survey", json=_ANSWERS)
            assert put.status_code == 401


class TestLicense:
    async def test_serves_the_service_agreement_and_a_digest_of_it_without_a_session(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        text = (
            files("switch_core")
            .joinpath("SERVICE_AGREEMENT.txt")
            .read_text(encoding="utf-8")
        )
        async with _client(_app(session_factory), None) as client:
            response = await client.get("/license")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "version": hashlib.sha256(text.encode()).hexdigest()[:16],
            "text": text,
        }
        assert text.startswith(
            "Switch AI Service Agreement\n\nPLEASE READ THIS SERVICE AGREEMENT"
        )
        assert text.endswith("\n\nEND OF SERVICE AGREEMENT\n")
        # Plain text, as the panel shows it: none of the page's Markdown.
        assert "**" not in text and "](" not in text and "\n#" not in text

    async def test_records_who_accepted_which_version_and_when(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        app = _app(session_factory)
        async with _client(app, user_id) as client:
            version = (await client.get("/license")).json()["version"]
            before = (await client.get("/auth/me/license")).json()
            accepted = await client.put("/auth/me/license", json={"version": version})
        assert before == {
            "version": version,
            "accepted_version": None,
            "accepted_at": None,
        }
        assert accepted.status_code == 200, accepted.text

        stored = await _stored(session_factory, user_id)
        assert stored.license_accepted_version == version
        assert stored.license_accepted_at is not None

        async with _client(app, user_id) as client:
            after = (await client.get("/auth/me/license")).json()
        assert after["accepted_version"] == version
        assert after["accepted_at"] is not None

    async def test_accepting_starts_the_persons_cloud_machine(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        warmed: list[tuple[str, str | None]] = []

        async def _warm(factory, user_id, tenant_id, config, settings) -> None:
            warmed.append((user_id, tenant_id))

        monkeypatch.setattr(license_acceptance, "warm_after_sign_in", _warm)
        user_id = await _seed_user(session_factory)
        async with _client(_app(session_factory), user_id) as client:
            version = (await client.get("/license")).json()["version"]
            refused = await client.put("/auth/me/license", json={"version": "older"})
            assert refused.status_code == 409
            assert warmed == []
            accepted = await client.put("/auth/me/license", json={"version": version})
        assert accepted.status_code == 200, accepted.text
        assert [each[0] for each in warmed] == [user_id]

    async def test_refuses_a_version_that_is_not_the_current_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        async with _client(_app(session_factory), user_id) as client:
            response = await client.put("/auth/me/license", json={"version": "older"})
        assert response.status_code == 409
        assert "has changed" in response.json()["detail"]
        assert (
            await _stored(session_factory, user_id)
        ).license_accepted_version is None

    def test_the_package_ships_the_repository_license_unchanged(self) -> None:
        # The source code license, shipped with every install; the repository's LICENSE is the source.
        shipped = files("switch_core").joinpath("LICENSE").read_text(encoding="utf-8")
        assert shipped == (_REPO / "LICENSE").read_text(encoding="utf-8"), (
            "core/switch_core/LICENSE differs from the repository's LICENSE: "
            "copy LICENSE over it."
        )


@pytest.fixture
def license_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """An install whose switch_core package lacks its service agreement."""
    license_acceptance._read_license.cache_clear()
    monkeypatch.setattr(license_acceptance, "files", lambda _package: tmp_path)
    yield
    license_acceptance._read_license.cache_clear()


class TestLicenseMissing:
    async def test_the_license_routes_answer_503_and_log_an_error(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        license_missing: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user_id = await _seed_user(session_factory)
        caplog.set_level(logging.ERROR, logger=license_acceptance.__name__)
        async with _client(_app(session_factory), user_id) as client:
            responses = [
                await client.get("/license"),
                await client.get("/auth/me/license"),
                await client.put("/auth/me/license", json={"version": "anything"}),
            ]
        for response in responses:
            assert response.status_code == 503, response.text
            assert "switch_core/SERVICE_AGREEMENT.txt" in response.json()["detail"]
        assert "license file shipped with switch_core" in caplog.text
        assert (
            await _stored(session_factory, user_id)
        ).license_accepted_version is None
