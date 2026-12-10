"""A person's milestones on their way in: each reported once, as theirs, with
how they got there, from wherever it happens."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import User
from switch_core.management.service import ManagementService
from switch_core.room_service import RoomCreateConfig, RoomService
from switch_core.telemetry import milestones
from switch_core.telemetry.buddies import Buddy
from switch_core.telemetry.milestones import making_from_template, reach
from switch_core.telemetry.origins import BUDDY_TEMPLATE_ID
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from tests.switch_core.bridges.agent.protocol.registration_harness import (
    make_service,
    register,
)
from tests.switch_core.telemetry.test_bridge_connect_reporting import (
    _service_with_telemetry,
)
from tests.switch_core.telemetry.test_preconfigured_connectors import (
    INSTALLED,
    _running,
)
from tests.telemetry_records import RecordingSink, recording_telemetry


async def _settled() -> None:
    async with asyncio.timeout(10):
        while pending := [t for t in milestones._running if not t.done()]:
            await asyncio.gather(*pending)


def _reached(sink: RecordingSink) -> list[tuple[str, str]]:
    return [
        (str(event["milestone"]), str(event["route"]))
        for event in sink.events("person_milestone")
    ]


def _user_id(person: str) -> str:
    return Pseudonyms(bytes(32)).of(person).user_id


async def _person(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        user = User(
            name="someone",
            email=f"someone-{uuid.uuid4().hex[:8]}@test",
            role="user",
            password_hash="x",
        )
        session.add(user)
        await session.commit()
        return user.id


class TestReach:
    async def test_a_milestone_is_reported_once_as_the_person(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        telemetry, sink = recording_telemetry()
        person = await _person(session_factory)
        asked: list[str] = []

        async def route() -> str:
            asked.append("asked")
            return "manual"

        for _ in range(2):
            reach(
                telemetry,
                session_factory,
                person=person,
                milestone="first_room",
                route=route,
                source="web",
            )
            await _settled()

        assert _reached(sink) == [("first_room", "manual")]
        # Worked out only for the milestone that was new.
        assert asked == ["asked"]
        (record,) = sink.sent
        assert record.identity["user_id"] == _user_id(person)
        assert record.properties["source"] == "web"
        assert isinstance(record.properties["seconds_since_signup"], float)

    async def test_once_across_processes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The claim is in the database: another process, which has not seen
        it taken, does not report it again."""
        telemetry, sink = recording_telemetry()
        person = await _person(session_factory)

        reach(
            telemetry,
            session_factory,
            person=person,
            milestone="first_room",
            route="manual",
            source="web",
        )
        await _settled()
        milestones.forget_seen_for_tests()
        reach(
            telemetry,
            session_factory,
            person=person,
            milestone="first_room",
            route="manual",
            source="web",
        )
        await _settled()

        assert _reached(sink) == [("first_room", "manual")]

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_nobody_or_telemetry_off_reports_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], enabled: bool
    ) -> None:
        sink = RecordingSink()
        telemetry = TelemetryService(
            sink=sink,
            enabled=enabled,
            client_id="deployment-uuid",
            version="1.0.0",
            telemetry_environment="prod",
            telemetry_internal=False,
            deployment_kind="self_hosted",
            pseudonyms=Pseudonyms(bytes(32)),
        )
        person = None if enabled else await _person(session_factory)

        reach(
            telemetry,
            session_factory,
            person=person,
            milestone="first_room",
            route="manual",
            source="web",
        )
        await _settled()

        assert sink.sent == []


class TestOwnAgentCreated:
    async def _registering(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> tuple[object, RecordingSink]:
        svc = make_service(session_factory)
        telemetry, sink = recording_telemetry()
        svc.telemetry = telemetry  # type: ignore[attr-defined]
        return svc, sink

    async def test_an_agent_made_by_hand(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, sink = await self._registering(session_factory)
        owner = await _person(session_factory)

        await register(svc, "helper", owner)  # type: ignore[arg-type]
        await _settled()

        assert _reached(sink) == [("own_agent_created", "manual")]
        (reached,) = [r for r in sink.sent if r.name == "switch_core.person_milestone"]
        assert reached.identity["user_id"] == _user_id(owner)

    async def test_an_agent_a_template_run_made(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, sink = await self._registering(session_factory)
        owner = await _person(session_factory)

        with making_from_template("official:feature-room"):
            await register(svc, "reviewer", owner)  # type: ignore[arg-type]
        await _settled()

        assert _reached(sink) == [("own_agent_created", "template")]

    async def test_a_switch_buddy_is_not_their_own_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, sink = await self._registering(session_factory)
        owner = await _person(session_factory)

        with making_from_template(BUDDY_TEMPLATE_ID):
            await register(svc, "buddy", owner)  # type: ignore[arg-type]
        await _settled()

        assert _reached(sink) == []

    async def test_a_subagent_is_its_parents_doing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, sink = await self._registering(session_factory)
        owner = await _person(session_factory)
        with making_from_template(BUDDY_TEMPLATE_ID):
            parent = await register(svc, "buddy", owner)  # type: ignore[arg-type]

        await register(svc, "buddy-sub", owner, parent_agent_id=parent)  # type: ignore[arg-type]
        await _settled()

        assert _reached(sink) == []


class TestFirstRoom:
    def _rooms(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> tuple[RoomService, RecordingSink]:
        service = RoomService.__new__(RoomService)
        telemetry, sink = recording_telemetry()
        service._telemetry = telemetry
        service._session_factory = session_factory
        return service, sink

    @pytest.mark.parametrize(
        ("kind", "from_template", "channel_type", "buddy", "expected"),
        [
            ("user", False, "channel_private", False, [("first_room", "manual")]),
            ("user", True, "channel_public", False, [("first_room", "template")]),
            ("agent", False, "channel_private", True, [("first_room", "buddy")]),
            # A direct chat, another agent's room and an adopted channel are
            # not a room someone made.
            ("user", False, "direct", False, []),
            ("agent", False, "channel_private", False, []),
            ("system", False, "channel_public", False, []),
        ],
    )
    async def test_whose_first_room_and_how(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        kind: str,
        from_template: bool,
        channel_type: str,
        buddy: bool,
        expected: list[tuple[str, str]],
    ) -> None:
        rooms, sink = self._rooms(session_factory)
        person = await _person(session_factory)

        rooms._reach_first_room(
            RoomCreateConfig(
                name="a room",
                description="",
                created_by=person,
                created_by_kind=kind,  # type: ignore[arg-type]
                from_template=from_template,
            ),
            channel_type,
            Buddy(owner=person) if buddy else None,
        )
        await _settled()

        assert _reached(sink) == expected


class TestProviderConnected:
    def _management(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> tuple[ManagementService, RecordingSink]:
        service = ManagementService.__new__(ManagementService)
        telemetry, sink = recording_telemetry()
        service.telemetry = telemetry
        service.session_factory = session_factory
        return service, sink

    async def test_a_device_signed_in_to_a_provider(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        management, sink = self._management(session_factory)
        owner = await _person(session_factory)
        device = SimpleNamespace(owner_id=owner)

        # Signed out, then signed in, then still signed in.
        management._reach_provider_connected({}, {"claude": "missing"}, device)  # type: ignore[arg-type]
        await _settled()
        management._reach_provider_connected(
            {"claude": "missing"},
            {"claude": "ok"},
            device,  # type: ignore[arg-type]
        )
        await _settled()
        management._reach_provider_connected({"claude": "ok"}, {"claude": "ok"}, device)  # type: ignore[arg-type]
        await _settled()

        assert _reached(sink) == [("provider_connected", "none")]
        (reached,) = sink.sent
        assert reached.identity["user_id"] == _user_id(owner)


class TestMessagingAppConnected:
    async def test_the_person_who_connected_it_and_not_the_setup_step(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service, sink = _service_with_telemetry(session_factory, installed_at=INSTALLED)
        person = await _person(session_factory)
        bundled = f"bundled-{uuid.uuid4().hex[:8]}"
        slack = f"slack-{uuid.uuid4().hex[:8]}"
        _running(service, bundled, preconfigured=True)
        _running(service, slack, preconfigured=False)
        service._connected_by[slack] = ("own_app", person)

        await service._report_connector_up(bundled, "mattermost", INSTALLED)
        await service._report_connector_up(slack, "slack", INSTALLED)
        await _settled()

        reached = [r for r in sink.sent if r.name == "switch_core.person_milestone"]
        assert [r.properties["milestone"] for r in reached] == [
            "messaging_app_connected"
        ]
        assert reached[0].identity["user_id"] == _user_id(person)
