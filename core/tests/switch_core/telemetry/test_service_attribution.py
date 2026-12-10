"""What the service adds to every event about where it came from and whose it
is, and the web dashboard's events it sends on."""

from __future__ import annotations

import json

import httpx
import pytest

from switch_core.observability.otlp import OtlpClient
from switch_core.telemetry.attribution import Attribution, attributed
from switch_core.telemetry.catalogue import CATALOGUE, TelemetryCatalogueError
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.sink import OtlpRelaySink
from switch_core.telemetry.web_catalogue import WEB_CATALOGUE
from tests.telemetry_records import RecordingSink

_KEY = bytes(range(32))


def _service(sink: object, *, enabled: bool = True) -> TelemetryService:
    return TelemetryService(
        sink=sink,  # type: ignore[arg-type]
        enabled=enabled,
        client_id="deployment-uuid",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="switch_cloud",
        pseudonyms=Pseudonyms(_KEY),
    )


class TestSource:
    async def test_every_event_says_where_it_came_from(self) -> None:
        sink = RecordingSink()
        service = _service(sink)

        service.emit("deployment_started", tenant_count=1)
        with attributed("console", person=None):
            service.emit("deployment_started", tenant_count=1)

        assert [record.properties["source"] for record in sink.sent] == [
            "system",
            "console",
        ]

    def test_no_event_declares_the_property_the_service_adds(self) -> None:
        assert not [event for event, spec in CATALOGUE.items() if "source" in spec]
        assert not [event for event, spec in WEB_CATALOGUE.items() if "source" in spec]


class TestPerson:
    async def test_a_persons_event_carries_their_ids_and_no_one_elses(self) -> None:
        sink = RecordingSink()
        service = _service(sink)
        ids = Pseudonyms(_KEY).of("user-1")

        with attributed("web", person="user-1"):
            service.emit("deployment_started", tenant_count=1)
        service.emit("deployment_started", tenant_count=1)

        assert sink.sent[0].identity == {
            "user_id": ids.user_id,
            "switch_trust.client_id": ids.device_id,
        }
        assert sink.sent[1].identity == {}

    async def test_the_account_id_never_reaches_the_relay(self) -> None:
        bodies: list[str] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            bodies.append(request.content.decode())
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = OtlpRelaySink(
            client=OtlpClient("https://relay.example", 5, {}, http),
            flush_interval_seconds=60.0,
            max_batch=200,
            max_buffered=10_000,
        )
        service = _service(sink)
        account = "3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83"

        with attributed("web", person=account):
            service.emit("deployment_started", tenant_count=1)
        await service.aclose()
        await http.aclose()

        (body,) = bodies
        assert account not in body
        (record,) = json.loads(body)["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        attributes = {
            attribute["key"]: next(iter(attribute["value"].values()))
            for attribute in record["attributes"]
        }
        ids = Pseudonyms(_KEY).of(account)
        assert attributes["user_id"] == ids.user_id
        assert attributes["switch_trust.client_id"] == ids.device_id
        assert attributes["source"] == "web"

    def test_ids_are_handed_out_only_while_reporting(self) -> None:
        assert _service(RecordingSink()).person_ids("user-1") == Pseudonyms(_KEY).of(
            "user-1"
        )
        assert _service(RecordingSink(), enabled=False).person_ids("user-1") is None

    async def test_an_event_can_be_attributed_away_from_this_task(self) -> None:
        sink = RecordingSink()
        service = _service(sink)

        service.emit_as(
            "deployment_started", Attribution("agent", "user-1"), tenant_count=1
        )

        (record,) = sink.sent
        assert record.properties["source"] == "agent"
        assert record.identity["user_id"] == Pseudonyms(_KEY).of("user-1").user_id


class TestWebEvents:
    async def test_a_web_event_goes_out_under_its_own_prefix(self) -> None:
        sink = RecordingSink()
        service = _service(sink)

        service.emit_web(
            "page_viewed",
            Attribution("web", "user-1"),
            1_795_000_000_000,
            page="/chats/agents/:id",
        )
        service.emit_web(
            "page_viewed", Attribution("web", None), None, page="/overview"
        )

        visit, without = sink.sent
        assert visit.name == "switch_web.page_viewed"
        assert visit.properties == {
            "page": "/chats/agents/:id",
            "flint.session_id": 1_795_000_000_000,
            "deployment_kind": "switch_cloud",
            "source": "web",
        }
        assert "flint.session_id" not in without.properties

    @pytest.mark.parametrize(
        ("event", "properties"),
        [
            ("not_an_event", {}),
            ("page_viewed", {"page": "/chats/agents/3f2a9c41"}),
            ("page_viewed", {"page": "/overview", "url": "/overview"}),
            ("page_viewed", {}),
        ],
    )
    def test_anything_undeclared_is_refused(
        self, event: str, properties: dict[str, str]
    ) -> None:
        with pytest.raises(TelemetryCatalogueError):
            _service(RecordingSink()).emit_web(
                event, Attribution("web", None), None, **properties
            )
