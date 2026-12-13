"""Tests for Switch's 2 official flagship workflow starters (PR 4).

Verifies that every shipped starter YAML validates against `WorkflowSpec`,
compiles cleanly to Template v2, passes `lint_template` with zero errors or
warnings, references only connectors in the Switch catalog, and has a
`sample_event` that matches its deterministic triggers and handoffs.
"""

from __future__ import annotations

from pathlib import Path

from switch_core.delivery.room_triggers import (
    HandoffTriggerConfig,
    RoomTriggerConfig,
    evaluate_message_triggers,
    evaluate_reaction_triggers,
)
from switch_core.template_lint import lint_template
from switch_core.workflows.compiler import compile_workflow_to_template_v2
from switch_core.workflows.starters import (
    get_workflow_starter,
    list_workflow_starters,
)

_CATALOG_DIR = (
    Path(__file__).resolve().parents[3] / "switch_core" / "connections" / "catalog"
)


def test_flagship_workflow_starters_ship_in_canonical_order() -> None:
    starters = list_workflow_starters()
    assert [s.id for s in starters] == [
        "pagerduty-incident-response",
        "pr-review-express",
    ]

    incident = get_workflow_starter("pagerduty-incident-response")
    assert incident is not None
    assert len(incident.spec.rooms) == 2
    assert [r.name for r in incident.spec.rooms] == [
        "#alerts-triage",
        "#incident-room",
    ]
    assert incident.spec.rooms[1].require_private is True
    assert sum(len(r.agents) for r in incident.spec.rooms) == 3
    assert len(incident.spec.handoffs) == 1

    pr_express = get_workflow_starter("pr-review-express")
    assert pr_express is not None
    assert len(pr_express.spec.rooms) == 1
    assert pr_express.spec.rooms[0].name == "#pr-reviews"
    assert len(pr_express.spec.rooms[0].agents) == 1


def test_every_starter_compiles_to_clean_template_v2_and_uses_real_connectors() -> None:
    catalog_slugs = {
        p.name
        for p in _CATALOG_DIR.iterdir()
        if p.is_dir() and (p / "connection.yaml").is_file()
    }
    for starter in list_workflow_starters():
        compiled = compile_workflow_to_template_v2(starter.spec)
        lint = lint_template(compiled)
        assert lint.errors == [], (starter.id, lint.errors)
        assert lint.warnings == [], (starter.id, lint.warnings)

        referenced_services = {
            conn.service for room in starter.spec.rooms for conn in room.connectors
        }
        assert referenced_services <= catalog_slugs, (
            starter.id,
            referenced_services - catalog_slugs,
        )
        assert set(starter.logos) <= catalog_slugs, starter.id


def test_every_starter_sample_event_triggers_deterministically() -> None:
    for starter in list_workflow_starters():
        ev = starter.sample_event
        room = next(r for r in starter.spec.rooms if r.key == ev.room_key)
        trigger_configs = [
            RoomTriggerConfig(
                kind=t.kind,
                pattern=t.pattern,
                emojis=tuple(t.emojis),
                cron=t.cron,
                timezone=t.timezone,
                label=t.label,
            )
            for t in room.triggers
        ]
        handoff_configs = [
            HandoffTriggerConfig(
                from_room=h.from_room,
                to_room=h.to_room,
                label=h.label,
                deterministic_reactions=tuple(h.deterministic_reactions),
            )
            for h in starter.spec.handoffs
            if h.from_room == ev.room_key
        ]

        url_matches = evaluate_message_triggers(
            room_id=f"sandbox-{ev.room_key}",
            body=ev.body,
            triggers=trigger_configs,
        )
        assert len(url_matches) >= 1, (
            f"{starter.id} sample_event matched no URL triggers"
        )

        if ev.reaction:
            rx_matches, handoff_matches = evaluate_reaction_triggers(
                room_id=f"sandbox-{ev.room_key}",
                message_ref="msg-sample",
                raw_reaction=ev.reaction,
                added=True,
                triggers=trigger_configs,
                handoffs=handoff_configs,
            )
            assert len(rx_matches) >= 1, (
                f"{starter.id} sample_event matched no reaction triggers"
            )
            if handoff_configs:
                assert len(handoff_matches) >= 1, (
                    f"{starter.id} sample_event matched no handoffs"
                )
