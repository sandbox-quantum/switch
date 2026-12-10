"""Consent, the wire format, and what happens when the relay misbehaves."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime

import httpx
import pytest

from switch_core.observability.otlp import OtlpClient
from switch_core.telemetry import sink as sink_module
from switch_core.telemetry.catalogue import (
    CATALOGUE,
    DEPLOYMENT_KIND_PROPERTY,
    TelemetryCatalogueError,
)
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService, emit_safely
from switch_core.telemetry.sink import NullSink, OtlpRelaySink, TelemetryRecord
from tests.switch_core.telemetry.test_catalogue import _valid_payload


def _relay_sink(
    http: httpx.AsyncClient,
    *,
    flush_interval_seconds: float = 60.0,
    max_batch: int = 200,
    max_buffered: int = 10_000,
) -> OtlpRelaySink:
    """A relay sink whose timer will not fire inside a test unless asked to:
    a test posts by closing it, or by filling a batch."""
    return OtlpRelaySink(
        client=OtlpClient("https://relay.example", 5, {}, http),
        flush_interval_seconds=flush_interval_seconds,
        max_batch=max_batch,
        max_buffered=max_buffered,
    )


class _RecordingSink:
    def __init__(self) -> None:
        self.sent: list[TelemetryRecord] = []
        self.closed = False

    def send(self, record: TelemetryRecord) -> None:
        self.sent.append(record)

    async def aclose(self) -> None:
        self.closed = True


def _service(sink: object, *, enabled: bool = True) -> TelemetryService:
    return TelemetryService(
        sink=sink,  # type: ignore[arg-type]
        enabled=enabled,
        client_id="deployment-uuid",
        version="1.2.3",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="self_hosted",
        pseudonyms=Pseudonyms(bytes(32)),
    )


class TestConsent:
    async def test_nothing_is_sent_when_telemetry_is_off(self) -> None:
        sink = _RecordingSink()
        service = _service(sink, enabled=False)

        service.emit("deployment_started", tenant_count=1)
        await service.aclose()

        assert sink.sent == []

    async def test_a_bad_event_is_still_caught_when_telemetry_is_off(self) -> None:
        """Validation runs regardless, so a mistake in a rarely-taken branch is
        found by whichever test exercises it rather than lying dormant until
        the day a deployment switches reporting on."""
        service = _service(_RecordingSink(), enabled=False)
        with pytest.raises(TelemetryCatalogueError):
            service.emit("deployment_started", tenant_count="one")  # type: ignore[arg-type]

    async def test_events_are_sent_when_telemetry_is_on(self) -> None:
        sink = _RecordingSink()
        service = _service(sink)

        service.emit("deployment_started", tenant_count=2)
        await service.aclose()

        assert [record.name for record in sink.sent] == [
            "switch_core.deployment_started"
        ]


class TestTagging:
    async def test_every_event_carries_the_deployment_and_service(self) -> None:
        sink = _RecordingSink()
        service = _service(sink)

        service.emit("deployment_started", tenant_count=1)
        await service.aclose()

        assert sink.sent[0].resource == {
            "switch_trust.client_id": "deployment-uuid",
            "switch_trust.env": "prod",
            "switch_trust.internal": "false",
            "service.version": "1.2.3",
        }

    @pytest.mark.parametrize("environment", ["prod", "staging", "dev", "local"])
    async def test_every_event_says_which_amplitude_project_it_belongs_in(
        self, environment: str
    ) -> None:
        """The relay sends each event to the Amplitude project its `switch_trust.env`
        names, so a development server's usage never lands in production's."""
        sink = _RecordingSink()
        service = TelemetryService(
            sink=sink,  # type: ignore[arg-type]
            enabled=True,
            client_id="deployment-uuid",
            version="1.2.3",
            telemetry_environment=environment,
            telemetry_internal=False,
            deployment_kind="self_hosted",
            pseudonyms=Pseudonyms(bytes(32)),
        )

        service.emit("deployment_started", tenant_count=1)
        await service.aclose()

        assert sink.sent[0].resource["switch_trust.env"] == environment

    @pytest.mark.parametrize(("internal", "sent"), [(True, "true"), (False, "false")])
    async def test_every_event_says_whether_the_deployment_is_the_companys_own(
        self, internal: bool, sent: str
    ) -> None:
        """So staff usage can be told from adoption without any identifier."""
        sink = _RecordingSink()
        service = TelemetryService(
            sink=sink,  # type: ignore[arg-type]
            enabled=True,
            client_id="deployment-uuid",
            version="1.2.3",
            telemetry_environment="prod",
            telemetry_internal=internal,
            deployment_kind="self_hosted",
            pseudonyms=Pseudonyms(bytes(32)),
        )

        service.emit("deployment_started", tenant_count=1)
        await service.aclose()

        assert sink.sent[0].resource["switch_trust.internal"] == sent

    @pytest.mark.parametrize(
        "kind", ["switch_cloud", "managed_by_console", "self_hosted"]
    )
    async def test_every_event_says_who_runs_the_deployment(self, kind: str) -> None:
        """An event property rather than a resource attribute: the relay
        passes event properties to Amplitude, so Switch Cloud's traffic can be
        filtered out of, or into, any chart."""
        sink = _RecordingSink()
        service = TelemetryService(
            sink=sink,  # type: ignore[arg-type]
            enabled=True,
            client_id="deployment-uuid",
            version="1.2.3",
            telemetry_environment="prod",
            telemetry_internal=False,
            deployment_kind=kind,  # type: ignore[arg-type]
            pseudonyms=Pseudonyms(bytes(32)),
        )

        service.emit("deployment_started", tenant_count=1)
        service.emit_at(
            "usage_day_counted",
            datetime(2026, 11, 2, 12, tzinfo=UTC),
            room_active=0,
            person_identity_active=0,
            bot_identity_active=0,
            account_active=0,
            agent_active=0,
            message_count=0,
            turn_human_to_agent=0,
            turn_agent_to_human=0,
            turn_agent_to_agent=0,
            console_account_active=0,
            console_only_account_active=0,
            unlinked_person_active=0,
            is_partial=False,
            tenant_failed_count=0,
        )
        await service.aclose()

        assert [record.properties["deployment_kind"] for record in sink.sent] == [
            kind,
            kind,
        ]

    def test_no_event_declares_the_property_the_service_adds(self) -> None:
        assert not [
            event
            for event, spec in CATALOGUE.items()
            if DEPLOYMENT_KIND_PROPERTY in spec
        ]

    async def test_an_unknown_version_is_omitted_rather_than_empty(self) -> None:
        """An absent attribute reads as "not known"; an empty string reads as a
        real version named nothing."""
        sink = _RecordingSink()
        service = TelemetryService(
            sink=sink,  # type: ignore[arg-type]
            enabled=True,
            client_id="deployment-uuid",
            version=None,
            telemetry_environment="prod",
            telemetry_internal=False,
            deployment_kind="self_hosted",
            pseudonyms=Pseudonyms(bytes(32)),
        )

        service.emit("deployment_started", tenant_count=1)
        await service.aclose()

        assert "service.version" not in sink.sent[0].resource


class TestFailuresDoNotReachTheCaller:
    async def test_a_sink_that_raises_does_not_surface(self) -> None:
        class _Broken:
            def send(self, record: TelemetryRecord) -> None:
                raise RuntimeError("relay on fire")

            async def aclose(self) -> None:
                return None

        service = _service(_Broken())
        service.emit("deployment_started", tenant_count=1)
        await service.aclose()  # must not raise

    def test_emit_safely_swallows_a_catalogue_mistake(self) -> None:
        """A bad event must not take down the room creation that reported it."""
        service = _service(_RecordingSink())
        emit_safely(service, "deployment_started", {"tenant_count": "one"})

    @pytest.mark.parametrize(
        ("event", "prop"),
        [
            ("bridge_connected", "failure_reason"),
            ("bridge_connected", "bridge_platform"),
            ("template_run", "template"),
            ("service_connected", "service"),
        ],
    )
    def test_emit_safely_logs_the_refused_property_but_not_its_value(
        self, event: str, prop: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The refused value is the free text the catalogue keeps off the
        wire; logging it would put it in the log pipeline instead."""
        leaked = "SlackApiError: invalid_auth for team acme-corp"
        payload = _valid_payload(event)
        payload[prop] = leaked
        service = _service(_RecordingSink())

        with caplog.at_level(logging.ERROR, logger="switch_core.telemetry.service"):
            emit_safely(service, event, payload)  # type: ignore[arg-type]

        assert f"'{event}'.{prop}: expected one of" in caplog.text
        assert "got a str outside them" in caplog.text
        assert leaked not in caplog.text

    def test_emit_safely_tolerates_no_service_at_all(self) -> None:
        emit_safely(None, "deployment_started", {"tenant_count": 1})

    def test_emit_outside_an_event_loop_does_not_raise(self) -> None:
        """Reported from a management command or a sync helper."""
        service = _service(_RecordingSink())
        service.emit("deployment_started", tenant_count=1)


class TestTheWireFormat:
    """The relay's expectations, which fail silently rather than loudly.

    The encoding itself belongs to `observability/otlp.py` and is tested
    there; what is pinned here is the part specific to a product event — that
    the name reaches both places the relay needs it, and that the shared
    encoder is being handed what it expects.
    """

    async def _capture(self, handler: object) -> dict:
        captured: dict = {}

        def _handle(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return handler(request)  # type: ignore[operator]

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        sink.send(
            TelemetryRecord(
                name="switch_core.usage_snapshot",
                properties={"room_count": 7, "from_template": True, "kind": "user"},
                resource={
                    "switch_trust.client_id": "deployment-uuid",
                    "switch_trust.env": "dev",
                    "switch_trust.internal": "false",
                },
                timestamp_ns=1_700_000_000_000_000_000,
                identity={},
            )
        )
        await sink.aclose()
        await http.aclose()
        return captured

    def _record(self, body: dict) -> dict:
        return body["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]

    async def test_the_event_name_is_sent_in_both_required_places(self) -> None:
        """The relay filters on the attribute and the exporter reads the field.
        Sending only one is accepted with a 200 and silently discarded."""
        record = self._record(await self._capture(lambda r: httpx.Response(200)))

        assert record["eventName"] == "switch_core.usage_snapshot"
        attributes = {a["key"]: a["value"] for a in record["attributes"]}
        assert attributes["event.name"] == {"stringValue": "switch_core.usage_snapshot"}

    async def test_identical_events_in_the_same_instant_stay_distinct(self) -> None:
        """The relay derives Amplitude's dedup key from the attributes, so two
        identical events with one timestamp would arrive as one without an id
        of their own."""
        captured: dict = {}

        def _handle(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        for _ in range(2):
            sink.send(
                TelemetryRecord(
                    name="switch_core.document_attached_to_room",
                    properties={},
                    resource={
                        "switch_trust.client_id": "deployment-uuid",
                        "switch_trust.env": "dev",
                        "switch_trust.internal": "false",
                    },
                    timestamp_ns=1_700_000_000_000_000_000,
                    identity={},
                )
            )
        await sink.aclose()
        await http.aclose()

        records = captured["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        ids = [
            {a["key"]: a["value"] for a in record["attributes"]}[
                sink_module.INSERT_ID_ATTRIBUTE
            ]["stringValue"]
            for record in records
        ]
        assert len(ids) == 2
        assert ids[0] != ids[1]
        assert all(len(str(uuid.UUID(each))) == 36 for each in ids)

    async def test_a_count_is_a_number_not_a_string(self) -> None:
        """OTLP renders `intValue` as a JSON string, which arrives in analytics
        as text and cannot be summed."""
        record = self._record(await self._capture(lambda r: httpx.Response(200)))
        attributes = {a["key"]: a["value"] for a in record["attributes"]}

        assert attributes["room_count"] == {"doubleValue": 7.0}

    async def test_a_boolean_stays_a_boolean(self) -> None:
        record = self._record(await self._capture(lambda r: httpx.Response(200)))
        attributes = {a["key"]: a["value"] for a in record["attributes"]}

        assert attributes["from_template"] == {"boolValue": True}

    async def test_a_false_and_a_zero_are_sent_rather_than_dropped(self) -> None:
        """Falsy values are where an encoder that tests `if value:` loses them,
        and a missing property reads downstream exactly like one never sent."""
        body: dict = {}

        def _handle(request: httpx.Request) -> httpx.Response:
            body.update(json.loads(request.content))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        sink.send(
            TelemetryRecord(
                name="switch_core.connector_added",
                properties={
                    "is_preconfigured": False,
                    "failed_attempts_before_success": 0,
                },
                resource={
                    "switch_trust.client_id": "deployment-uuid",
                    "switch_trust.env": "prod",
                    "switch_trust.internal": "false",
                },
                timestamp_ns=1_700_000_000_000_000_000,
                identity={},
            )
        )
        await sink.aclose()
        await http.aclose()
        attributes = {a["key"]: a["value"] for a in self._record(body)["attributes"]}

        assert attributes["is_preconfigured"] == {"boolValue": False}
        assert attributes["failed_attempts_before_success"] == {"doubleValue": 0.0}

    async def test_the_body_carries_the_name_so_the_log_line_is_not_blank(
        self,
    ) -> None:
        record = self._record(await self._capture(lambda r: httpx.Response(200)))

        assert record["body"] == {"stringValue": "switch_core.usage_snapshot"}

    async def test_the_deployment_is_identified_on_the_resource(self) -> None:
        body = await self._capture(lambda r: httpx.Response(200))
        resource = {
            a["key"]: a["value"]
            for a in body["resourceLogs"][0]["resource"]["attributes"]
        }

        assert resource["switch_trust.client_id"] == {"stringValue": "deployment-uuid"}
        assert resource["service.name"] == {"stringValue": "switch-core"}
        # The relay sends each event to the Amplitude project this names.
        assert resource["switch_trust.env"] == {"stringValue": "dev"}
        assert resource["switch_trust.internal"] == {"stringValue": "false"}

    async def test_the_sink_sends_no_service_or_environment_name_a_record_carries(
        self,
    ) -> None:
        """The sink decides what names the service, so a caller that tagged a
        record with operator-set text still cannot send it."""
        bodies: list[str] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            bodies.append(request.content.decode())
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        sink.send(
            TelemetryRecord(
                name="switch_core.deployment_started",
                properties={"tenant_count": 1},
                resource={
                    "service.name": "acme-corp-switch",
                    "deployment.environment": "acme-corp-prod",
                    "switch_trust.client_id": "deployment-uuid",
                    "switch_trust.env": "prod",
                    "switch_trust.internal": "false",
                },
                timestamp_ns=1,
                identity={},
            )
        )
        await sink.aclose()
        await http.aclose()

        [raw] = bodies
        body = json.loads(raw)
        resource = {
            a["key"]: a["value"]
            for a in body["resourceLogs"][0]["resource"]["attributes"]
        }
        assert "acme" not in raw
        assert resource["service.name"] == {"stringValue": "switch-core"}
        assert "deployment.environment" not in resource
        assert body["resourceLogs"][0]["scopeLogs"][0]["scope"]["name"] == "switch-core"

    async def test_it_posts_to_the_logs_signal(self) -> None:
        """Not `/v1/metrics`: the relay routes on log records, and a metric
        would be dropped without complaint."""
        seen: list[str] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        sink.send(_a_record())
        await sink.aclose()
        await http.aclose()

        assert seen == ["https://relay.example/v1/logs"]

    async def test_no_credential_is_sent(self) -> None:
        """The relay takes none, and holds the vendor keys itself."""
        seen: dict[str, str] = {}

        def _handle(request: httpx.Request) -> httpx.Response:
            seen.update(request.headers)
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        sink.send(_a_record())
        await sink.aclose()
        await http.aclose()

        assert "authorization" not in seen
        assert "x-api-key" not in seen


class TestTheRelayMisbehaving:
    """Every failure is logged and dropped. None reaches the caller."""

    async def _send_against(self, handler: object) -> None:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)  # type: ignore[arg-type]
        )
        sink = _relay_sink(http)
        sink.send(_a_record())
        await sink.aclose()
        await http.aclose()

    @staticmethod
    def _refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    @staticmethod
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    @staticmethod
    def _slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow")

    @pytest.mark.parametrize(
        "handler",
        [_refuse, _boom, _slow],
        ids=["refusal", "network_error", "timeout"],
    )
    async def test_a_failure_is_swallowed(self, handler: object) -> None:
        await self._send_against(handler)

    async def test_a_partial_success_inside_a_200_is_noticed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A 200 does not mean the record was kept. Without this a
        misconfigured deployment reports nothing and looks healthy doing it."""
        with caplog.at_level("WARNING"):
            await self._send_against(
                lambda r: httpx.Response(
                    200, json={"partialSuccess": {"rejectedLogRecords": "1"}}
                )
            )

        assert "rejected 1 of 1" in caplog.text

    async def test_a_partial_success_reports_what_was_lost_not_the_batch(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One rejected record out of a batch is one lost, not the batch:
        reporting the whole batch as unsent misstates the loss and sends an
        operator after the wrong problem."""
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={
                        "partialSuccess": {
                            "rejectedLogRecords": "1",
                            "errorMessage": "too many attributes",
                        }
                    },
                )
            )
        )
        sink = _relay_sink(http)
        for _ in range(3):
            sink.send(_a_record())
        with caplog.at_level("WARNING"):
            await sink.aclose()
        await http.aclose()

        assert "rejected 1 of 3" in caplog.text
        assert "too many attributes" in caplog.text
        assert "was not sent" not in caplog.text

    async def test_an_empty_200_is_not_treated_as_a_rejection(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            await self._send_against(lambda r: httpx.Response(200))

        assert "was not sent" not in caplog.text


def _a_record() -> TelemetryRecord:
    return TelemetryRecord(
        name="switch_core.deployment_started",
        properties={"tenant_count": 1},
        resource={
            "switch_trust.client_id": "deployment-uuid",
            "switch_trust.env": "dev",
            "switch_trust.internal": "false",
        },
        timestamp_ns=1,
        identity={},
    )


class TestBatching:
    """The message events fire once per message, so the relay sink posts many
    events per request rather than one request per event."""

    async def test_events_wait_and_go_together(self) -> None:
        bodies: list[dict] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http)
        for name in ("switch_core.message_sent", "switch_core.agent_message_received"):
            sink.send(TelemetryRecord(name, {}, _a_record().resource, 1, {}))

        assert bodies == []
        await sink.aclose()
        await http.aclose()

        assert len(bodies) == 1
        records = bodies[0]["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        # Each record keeps its own name, in both places the relay reads it.
        assert [r["eventName"] for r in records] == [
            "switch_core.message_sent",
            "switch_core.agent_message_received",
        ]
        assert [r["body"]["stringValue"] for r in records] == [
            r["eventName"] for r in records
        ]

    async def test_a_full_batch_goes_without_waiting_for_the_timer(self) -> None:
        posted = asyncio.Event()
        sizes: list[int] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sizes.append(len(body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]))
            posted.set()
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http, max_batch=3)
        for _ in range(3):
            sink.send(_a_record())

        async with asyncio.timeout(2):
            await posted.wait()
        await sink.aclose()
        await http.aclose()

        assert sizes == [3]

    async def test_events_arriving_mid_post_wait_for_the_next_flush(self) -> None:
        """A flush posts what it found and no more. Draining until empty would,
        under steady traffic, post back to back in batches of a few events and
        never return to waiting — the per-event request load batching is for."""
        sizes: list[int] = []
        in_flight = asyncio.Event()
        release = asyncio.Event()

        async def _handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sizes.append(len(body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]))
            in_flight.set()
            await release.wait()
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http, max_batch=2)
        sink.send(_a_record())
        sink.send(_a_record())
        async with asyncio.timeout(2):
            await in_flight.wait()
        sink.send(_a_record())
        release.set()
        await asyncio.sleep(0.05)

        assert sizes == [2]
        await sink.aclose()
        await http.aclose()
        assert sizes == [2, 1]

    async def test_the_timer_posts_a_partial_batch(self) -> None:
        posted = asyncio.Event()

        def _handle(request: httpx.Request) -> httpx.Response:
            posted.set()
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http, flush_interval_seconds=0.01)
        sink.send(_a_record())

        async with asyncio.timeout(2):
            await posted.wait()
        await sink.aclose()
        await http.aclose()

    async def test_a_full_buffer_drops_rather_than_grows(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        bodies: list[dict] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http, max_batch=100, max_buffered=2)
        with caplog.at_level("WARNING"):
            for _ in range(3):
                sink.send(_a_record())
        await sink.aclose()
        await http.aclose()

        assert "buffer is full" in caplog.text
        sent = [
            r
            for body in bodies
            for r in body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        ]
        assert len(sent) == 2

    async def test_drops_after_the_last_warning_are_reported_at_shutdown(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The warning is rate-limited, so drops after it would otherwise never
        be logged if no later drop came along to carry them."""
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200))
        )
        sink = _relay_sink(http, max_batch=100, max_buffered=1)
        sink.send(_a_record())
        with caplog.at_level("WARNING"):
            for _ in range(4):
                sink.send(_a_record())
            await sink.aclose()
        await http.aclose()

        warnings = [
            r.getMessage() for r in caplog.records if "buffer is full" in r.getMessage()
        ]
        assert len(warnings) == 2
        assert "1 event(s) dropped" in warnings[0]
        assert "3 event(s) dropped" in warnings[1]

    async def test_a_batch_that_cannot_be_built_costs_only_itself(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A flush takes the whole buffer at once, so one bad batch must not
        take the batches after it down with it."""
        posted: list[int] = []

        def _handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            posted.append(len(body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http, max_batch=1)
        post = sink._post
        calls = 0

        async def _first_one_breaks(batch: object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError("bug in building the batch")
            await post(batch)  # type: ignore[arg-type]

        sink._post = _first_one_breaks  # type: ignore[method-assign]
        for _ in range(3):
            sink.send(_a_record())
        with caplog.at_level("WARNING"):
            await sink.aclose()
        await http.aclose()

        assert posted == [1, 1]
        assert "batch of 1 event(s) could not be built" in caplog.text

    async def test_events_after_shutdown_are_warned_about_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200))
        )
        sink = _relay_sink(http)
        await sink.aclose()
        with caplog.at_level("WARNING"):
            for _ in range(3):
                sink.send(_a_record())
        await http.aclose()

        late = [
            r
            for r in caplog.records
            if "arrived after shutdown began" in r.getMessage()
        ]
        assert len(late) == 1

    async def test_events_dropped_during_the_final_flush_are_all_counted(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Senders keep running while shutdown waits on the last POST. The
        warning is rate-limited, so the drops after its first line are tallied
        when the flush ends rather than never."""
        release = asyncio.Event()

        async def _slow(request: httpx.Request) -> httpx.Response:
            await release.wait()
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_slow))
        sink = _relay_sink(http)
        sink.send(_a_record())
        with caplog.at_level("WARNING"):
            closing = asyncio.create_task(sink.aclose())
            await asyncio.sleep(0)
            for _ in range(3):
                sink.send(_a_record())
            release.set()
            await closing
        await http.aclose()

        late = [
            r.getMessage()
            for r in caplog.records
            if "arrived after shutdown began" in r.getMessage()
        ]
        assert len(late) == 2
        assert "2 more telemetry event(s)" in late[1]

    async def test_a_failed_batch_names_what_it_lost(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(503))
        )
        sink = _relay_sink(http)
        sink.send(_a_record())
        with caplog.at_level("WARNING"):
            await sink.aclose()
        await http.aclose()

        assert "switch_core.deployment_started" in caplog.text


class TestShutdown:
    """The last flush runs under a fraction of a second. What it cannot post is
    counted, and a slow request already in flight does not hold the rest."""

    async def test_a_slow_post_in_flight_does_not_hold_back_the_rest(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        in_flight = asyncio.Event()
        posted: list[int] = []

        async def _handle(request: httpx.Request) -> httpx.Response:
            if not in_flight.is_set():
                in_flight.set()
                await asyncio.sleep(10)
            body = json.loads(request.content)
            posted.append(len(body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]))
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
        sink = _relay_sink(http, max_batch=1)
        sink.send(_a_record())
        async with asyncio.timeout(2):
            await in_flight.wait()
        sink.send(_a_record())
        sink.send(_a_record())

        with caplog.at_level("WARNING"), pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await sink.aclose()
        await http.aclose()

        assert posted == [1, 1]
        assert (
            "1 telemetry event(s) were never sent: shutdown ran out of time"
            in caplog.text
        )

    async def test_what_the_timeout_cuts_off_is_counted(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Both the batches still waiting and the ones abandoned mid-request:
        a batch leaves the buffer before it is posted, so counting only what
        is left would report nothing lost for a request the timeout cut off."""
        monkeypatch.setattr(sink_module, "_SHUTDOWN_CONCURRENCY", 2)

        async def _hang(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(10)
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_hang))
        sink = _relay_sink(http, max_batch=2)
        for _ in range(5):
            sink.send(_a_record())

        with caplog.at_level("WARNING"), pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                await sink.aclose()
        await http.aclose()

        assert "5 telemetry event(s) were never sent" in caplog.text

    async def test_the_drop_tallies_survive_the_timeout(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def _hang(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(10)
            return httpx.Response(200)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_hang))
        sink = _relay_sink(http, max_batch=100, max_buffered=1)
        sink.send(_a_record())
        with caplog.at_level("WARNING"):
            for _ in range(3):
                sink.send(_a_record())
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    await sink.aclose()
        await http.aclose()

        full = [
            r.getMessage() for r in caplog.records if "buffer is full" in r.getMessage()
        ]
        assert "2 event(s) dropped" in full[-1]

    async def test_a_relay_that_refuses_at_shutdown_is_not_fed_the_rest(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        requests = 0

        def _refuse(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            return httpx.Response(503)

        http = httpx.AsyncClient(transport=httpx.MockTransport(_refuse))
        sink = _relay_sink(http, max_batch=1)
        for _ in range(10):
            sink.send(_a_record())
        with caplog.at_level("WARNING"):
            await sink.aclose()
        await http.aclose()

        assert requests <= sink_module._SHUTDOWN_CONCURRENCY
        assert (
            f"{10 - requests} telemetry event(s) were never sent: the relay "
            "refused a batch at shutdown"
        ) in caplog.text

    async def test_a_clean_shutdown_reports_nothing_lost(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200))
        )
        sink = _relay_sink(http, max_batch=1)
        for _ in range(10):
            sink.send(_a_record())
        with caplog.at_level("WARNING"):
            await sink.aclose()
        await http.aclose()

        assert "never sent" not in caplog.text


class TestNullSink:
    async def test_it_discards_and_closes(self) -> None:
        sink = NullSink()
        sink.send(TelemetryRecord("switch_core.x", {}, {}, 1, {}))
        await sink.aclose()


class TestHandOff:
    async def test_the_sink_has_the_event_as_soon_as_emit_returns(self) -> None:
        """No task per event: the message events fire once per message, and the
        sink only buffers, so a task would be pure overhead on the loop."""
        sink = _RecordingSink()
        service = _service(sink)

        service.emit("deployment_started", tenant_count=1)

        assert [record.name for record in sink.sent] == [
            "switch_core.deployment_started"
        ]

    async def test_closing_the_service_closes_the_sink(self) -> None:
        """The sink posts what it still holds when closed: the events worth
        losing least are the ones emitted just before the process goes away."""
        sink = _RecordingSink()
        service = _service(sink)

        await service.aclose()

        assert sink.closed
