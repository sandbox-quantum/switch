"""The catalogue is the privacy boundary, so these are the tests that matter.

Everything here is about what *cannot* reach the relay. The counterpart to the
Console's own catalogue test, which tries to smuggle a room name into every
event and asserts it never arrives — the same trick is played below, because
the rule ("no identifier for anything inside a deployment") is only a rule if
something enforces it.
"""

from __future__ import annotations

import pytest

from switch_core.providers.registry import agent_providers
from switch_core.telemetry.catalogue import (
    CATALOGUE,
    EVENT_NAME_PREFIX,
    KNOWN_RUNTIMES,
    TelemetryCatalogueError,
    event_spec,
    validate,
    wire_name,
)
from switch_core.telemetry.service import SERVICE_PROPERTIES
from tests.telemetry_records import recording_telemetry

# Anything that would identify something inside a deployment. None of these is
# a declared property of any event, and none may become one without this test
# being changed deliberately.
FORBIDDEN_PROPERTIES = (
    "room_id",
    "room_name",
    "tenant_id",
    "tenant_name",
    "agent_id",
    "agent_name",
    "user_id",
    "user_email",
    "message_id",
    "message_body",
    "channel_id",
    "channel_name",
    "external_channel_id",
    "display_name",
    "hostname",
    "repo_dir",
    "file_path",
    "error_message",
    "stack_trace",
)


def _one_valid_value(spec: object) -> object:
    """A value the property will accept, whatever kind it is."""
    kind = type(spec).__name__
    if kind == "_Optional":
        return _one_valid_value(spec.kind)  # type: ignore[attr-defined]
    if kind == "_Number":
        return 1
    if kind == "_Boolean":
        return True
    if kind == "_Ref":
        return "3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83"
    return sorted(spec.values)[0]  # type: ignore[attr-defined]


def _valid_payload(event: str) -> dict[str, object]:
    return {name: _one_valid_value(spec) for name, spec in event_spec(event).items()}


def _required(event: str) -> list[str]:
    """The properties `event` must always carry, sorted."""
    return sorted(
        name
        for name, spec in event_spec(event).items()
        if type(spec).__name__ != "_Optional"
    )


class TestNothingIdentifyingCanBeSent:
    def test_no_event_declares_an_identifying_property(self) -> None:
        """The rule, stated against the catalogue rather than against a payload.

        A property added under one of these names would pass every other test
        in this file, because the machinery would happily carry it. This is
        the one that says it may not exist at all.
        """
        offenders = {
            f"{event}.{name}"
            for event, spec in ((e, event_spec(e)) for e in CATALOGUE)
            for name in spec
            if name in FORBIDDEN_PROPERTIES
        }
        assert not offenders, (
            f"{sorted(offenders)} name something inside a deployment. Telemetry "
            "never identifies anything inside a deployment — see "
            "docs/old/telemetry-events.md. "
            "If a new property genuinely needs to identify something, that is a "
            "decision for the InfoSec review, not for this file."
        )

    @pytest.mark.parametrize("event", sorted(CATALOGUE))
    def test_an_identifier_smuggled_alongside_valid_properties_is_refused(
        self, event: str
    ) -> None:
        """The Console's trick: a real payload with one extra field."""
        payload = _valid_payload(event)
        payload["room_name"] = "incident-response"
        with pytest.raises(TelemetryCatalogueError, match="does not declare"):
            validate(event, payload)  # type: ignore[arg-type]

    def test_an_undeclared_event_is_refused(self) -> None:
        with pytest.raises(TelemetryCatalogueError, match="not a telemetry event"):
            validate("room_secretly_inspected", {})


class TestThePropertySetIsExact:
    @pytest.mark.parametrize("event", sorted(CATALOGUE))
    def test_a_declared_payload_is_accepted(self, event: str) -> None:
        validate(event, _valid_payload(event))  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "event", sorted(event for event in CATALOGUE if _required(event))
    )
    def test_a_missing_property_is_refused(self, event: str) -> None:
        """Every event of a name carries the same keys every time.

        Not a privacy rule but a charting one: a property that is sometimes
        absent cannot be grouped on, and the absence is invisible in the tool.
        """
        payload = _valid_payload(event)
        payload.pop(_required(event)[0])
        with pytest.raises(TelemetryCatalogueError, match="is missing"):
            validate(event, payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize("event", sorted(CATALOGUE))
    def test_a_required_property_may_not_be_none(self, event: str) -> None:
        required = _required(event)
        if not required:
            return
        payload = _valid_payload(event)
        payload[required[0]] = None
        with pytest.raises(TelemetryCatalogueError, match="required"):
            validate(event, payload)  # type: ignore[arg-type]

    def test_an_optional_property_may_be_left_out_or_none(self) -> None:
        """An age that could not be read is absent on the wire, which every
        aggregation skips, rather than a sentinel every chart must filter."""
        payload = _valid_payload("room_archived")
        payload.pop("age_days")
        validate("room_archived", payload)  # type: ignore[arg-type]
        payload["age_days"] = None
        validate("room_archived", payload)  # type: ignore[arg-type]

    def test_an_optional_property_still_checks_its_value(self) -> None:
        payload = _valid_payload("room_archived")
        payload["age_days"] = "old"
        with pytest.raises(TelemetryCatalogueError, match="expected a number"):
            validate("room_archived", payload)  # type: ignore[arg-type]


class TestValuesAreClosed:
    def test_a_value_outside_its_set_is_refused(self) -> None:
        payload = _valid_payload("bridge_connected")
        payload["bridge_platform"] = "unregistered_platform"
        with pytest.raises(TelemetryCatalogueError, match="expected one of"):
            validate("bridge_connected", payload)  # type: ignore[arg-type]

    def test_free_text_where_a_set_belongs_is_refused(self) -> None:
        """The case that matters: an exception message reaching `failure_reason`."""
        payload = _valid_payload("bridge_connected")
        payload["failure_reason"] = "SlackApiError: invalid_auth for team acme-corp"
        with pytest.raises(TelemetryCatalogueError, match="expected one of"):
            validate("bridge_connected", payload)  # type: ignore[arg-type]

    def test_a_boolean_is_not_a_number(self) -> None:
        """`bool` subclasses `int`, so a count set to True would otherwise pass
        and be reported as 1."""
        payload = _valid_payload("agent_deleted")
        payload["room_count"] = True
        with pytest.raises(TelemetryCatalogueError, match="expected a number"):
            validate("agent_deleted", payload)  # type: ignore[arg-type]

    def test_a_number_is_not_a_string(self) -> None:
        payload = _valid_payload("agent_deleted")
        payload["room_count"] = "lots"
        with pytest.raises(TelemetryCatalogueError, match="expected a number"):
            validate("agent_deleted", payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_a_non_finite_count_is_refused(self, value: float) -> None:
        """JSON has no NaN or infinity, so none of them can reach Amplitude as
        a number whatever the relay does with it."""
        payload = _valid_payload("agent_deleted")
        payload["room_count"] = value
        with pytest.raises(TelemetryCatalogueError, match="finite"):
            validate("agent_deleted", payload)  # type: ignore[arg-type]

    async def test_a_room_or_agent_id_leaves_only_as_its_keyed_id(self) -> None:
        """What the caller passes is the id; what is sent is a keyed id made
        from it, the same each time and never the id itself."""
        service, sink = recording_telemetry()
        room = "3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83"
        for _ in range(2):
            service.emit(
                "room_archived", **{**_valid_payload("room_archived"), "room_ref": room}
            )
        first, second = (record.properties["room_ref"] for record in sink.sent)
        assert first == second != room
        assert len(first) == 32 and room.replace("-", "") not in first

    def test_no_event_declares_what_the_service_adds(self) -> None:
        """The service adds these to every event, so one an event declared
        would be overwritten, or overwrite them."""
        offenders = {
            f"{event}.{name}"
            for event, spec in CATALOGUE.items()
            for name in spec
            if name in SERVICE_PROPERTIES
        }
        assert not offenders


class TestNaming:
    def test_every_event_is_snake_case(self) -> None:
        offenders = [
            event
            for event in CATALOGUE
            if not event.replace("_", "").isalnum() or event != event.lower()
        ]
        assert not offenders

    def test_every_property_is_snake_case(self) -> None:
        offenders = [
            f"{event}.{name}"
            for event, spec in ((e, event_spec(e)) for e in CATALOGUE)
            for name in spec
            if not name.replace("_", "").isalnum() or name != name.lower()
        ]
        assert not offenders

    def test_the_wire_name_is_prefixed_by_product(self) -> None:
        """One Amplitude project holds several products, so the prefix is what
        keeps `room_created` here apart from the Console's."""
        assert wire_name("room_created") == f"{EVENT_NAME_PREFIX}.room_created"
        assert EVENT_NAME_PREFIX == "switch_core"


class TestAgentRuntimes:
    """`unknown` is a lookup that failed, so only the event that looks the
    agent up may carry it. Everywhere else the runtime comes from an agent in
    hand, and `unknown` there would be a bug hiding as a value."""

    def test_the_sent_event_may_say_its_runtime_is_unknown(self) -> None:
        payload = _valid_payload("message_sent")
        payload["known_agent_type"] = "unknown"
        validate("message_sent", payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "event", ["agent_message_received", "first_agent_registered"]
    )
    def test_events_with_the_agent_in_hand_may_not(self, event: str) -> None:
        payload = _valid_payload(event)
        payload["known_agent_type"] = "unknown"
        with pytest.raises(TelemetryCatalogueError, match="expected one of"):
            validate(event, payload)  # type: ignore[arg-type]

    def test_every_runtime_switch_offers_is_known_by_name(self) -> None:
        """A runtime missing here is reported as `other`, so its agents vanish
        from every breakdown by runtime."""
        offered = {provider.known_agent_type for provider in agent_providers()}

        assert offered == set(KNOWN_RUNTIMES)
