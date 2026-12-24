"""Every event fits through the relay's limits, with room to spare.

The relay drops any log record carrying more than 128 attributes, and any
event whose JSON is over 32 KiB never reaches Amplitude. It answers 200 either
way. An event that grew past either would vanish from the dashboard with
nothing anywhere reporting a fault. They are the silent drops at the relay that
Switch itself controls, so the margins are held here, beside the catalogue.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from switch_core.observability.otlp import OtlpClient
from switch_core.telemetry.catalogue import (
    BOOLEAN,
    CATALOGUE,
    NUMBER,
    PropertyType,
    _Optional,
    _Ref,
    event_spec,
)
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.sink import OtlpRelaySink, TelemetryRecord

# `filter/guard` in the relay's collector config: `Len(attributes) > 128`.
RELAY_ATTRIBUTE_CAP = 128
# Headroom, so an event growing toward the cap is caught in review rather than
# after its records have started disappearing.
MAX_ATTRIBUTES = 100
# `max_event_bytes` on the relay's Amplitude exporter: a larger event is dropped.
RELAY_EVENT_BYTES = 32768
# Half of it. Measured on the OTLP attributes, which wrap each value in more
# JSON than the Amplitude event does, so this over-counts.
MAX_EVENT_BYTES = RELAY_EVENT_BYTES // 2


class _Capture:
    def __init__(self) -> None:
        self.sent: list[TelemetryRecord] = []

    def send(self, record: TelemetryRecord) -> None:
        self.sent.append(record)

    async def aclose(self) -> None:
        return None


_AN_ID = "3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83"


def _example(kind: PropertyType) -> Any:
    """A value the catalogue accepts for a property of this kind."""
    if isinstance(kind, _Optional):
        return _example(kind.kind)
    if kind is NUMBER:
        return 1
    if kind is BOOLEAN:
        return True
    if isinstance(kind, _Ref):
        return _AN_ID
    return sorted(kind.values)[0]  # type: ignore[attr-defined]


def _largest(kind: PropertyType) -> Any:
    """The longest value the catalogue accepts for a property of this kind."""
    if isinstance(kind, _Optional):
        return _largest(kind.kind)
    if kind is NUMBER:
        return -123456789012345.67
    if kind is BOOLEAN:
        return False
    if isinstance(kind, _Ref):
        # The id itself never reaches the wire: the service replaces it with
        # a fixed-length keyed id (`Pseudonyms.ref`) before dispatch, so its
        # own length does not matter here.
        return _AN_ID
    return max(kind.values, key=len)  # type: ignore[attr-defined]


async def _attributes_on_the_wire(
    event: str, value: Callable[[PropertyType], Any] = _example
) -> list[dict[str, Any]]:
    """The log record's attributes exactly as the relay would receive them:
    validated by the service, encoded by the sink."""
    capture = _Capture()
    service = TelemetryService(
        sink=capture,  # type: ignore[arg-type]
        enabled=True,
        client_id="11111111-1111-1111-1111-111111111111",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="self_hosted",
        pseudonyms=Pseudonyms(bytes(32)),
    )
    service.emit(event, **{key: value(kind) for key, kind in event_spec(event).items()})
    await service.aclose()

    body: dict[str, Any] = {}

    def _handle(request: httpx.Request) -> httpx.Response:
        body.update(json.loads(request.content))
        return httpx.Response(200)

    http = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
    [record] = capture.sent
    sink = OtlpRelaySink(
        client=OtlpClient("https://relay.example", 5, {}, http),
        flush_interval_seconds=60.0,
        max_batch=200,
        max_buffered=10_000,
    )
    sink.send(record)
    await sink.aclose()
    await http.aclose()
    return body["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["attributes"]


@pytest.mark.parametrize("event", sorted(CATALOGUE))
async def test_every_event_fits_through_the_relay(event: str) -> None:
    attributes = await _attributes_on_the_wire(event)

    assert len(attributes) <= MAX_ATTRIBUTES, (
        f"{event} carries {len(attributes)} attributes on the wire. The relay "
        f"drops any record over {RELAY_ATTRIBUTE_CAP} and still answers 200, "
        f"so this event is close to vanishing without a trace. Split it."
    )


@pytest.mark.parametrize("event", sorted(CATALOGUE))
async def test_every_event_stays_well_under_the_relays_event_size(event: str) -> None:
    attributes = await _attributes_on_the_wire(event, _largest)
    size = len(json.dumps(attributes))

    assert size <= MAX_EVENT_BYTES, (
        f"{event} is {size} bytes of attributes at its largest. The relay drops "
        f"any Amplitude event over {RELAY_EVENT_BYTES} bytes and still answers "
        f"200, so this event is close to vanishing from Amplitude. Split it."
    )
