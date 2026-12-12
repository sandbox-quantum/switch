"""The room templates that come with Switch: one document each in
official_templates/rooms/, each creating a room and its agents, and never
revised."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from switch_core import official_templates as official
from switch_core.agent_templates import plan_template
from switch_core.management.schemas import MAX_INSTRUCTIONS_BYTES
from switch_core.official_templates import official_templates
from switch_core.providers.registry import provider_ids
from switch_core.rooms_yaml import RoomSpec
from switch_core.template_lint import lint_template

_ROOMS = (
    Path(__file__).resolve().parents[2] / "switch_core" / "official_templates" / "rooms"
)
_DOCUMENTS = sorted(p for p in _ROOMS.glob("*.yaml") if p.name != "catalogue.yaml")
_BUILTINS = {
    "$creator": "zoe",
    "$creator_email": "zoe@example.com",
    "$date": "2026-11-11",
    "$timestamp": "0",
    "$agents_dir": "/home/zoe/agents",
}
_MACHINES = [
    {
        "id": "m-laptop",
        "name": "laptop",
        "state": "online",
        "providers": [{"provider": "claude", "installed": True, "auth": "ok"}],
    }
]


def _rooms() -> list:
    return [t for t in official_templates() if t.kind == "room"]


def _inputs(params: dict) -> dict:
    """A value for every param a run must be given."""
    inputs: dict = {"bridge": "Slack", "machine": "laptop"}
    for name, spec in params.items():
        if spec["type"] == "provider":
            inputs[name] = "claude"
        elif spec["type"] == "enum":
            inputs[name] = spec["enum"][0]
        elif spec["type"] == "string":
            inputs[name] = f"{name} one"
    return inputs


def test_the_35_room_templates_are_served():
    rooms = _rooms()
    assert len(rooms) == 35 == len({t.id for t in rooms})
    assert all(t.removable for t in rooms)
    assert [t.id for t in rooms] == [f"official:{p.stem}" for p in _DOCUMENTS]
    agents = [t for t in official_templates() if t.kind == "agent"]
    assert agents and not any(t.removable for t in agents)


def test_every_room_template_plans_its_room_and_agents():
    for template in _rooms():
        assert template.name and template.description, template.id
        assert template.use_case, template.id
        assert template.version == 1
        result = lint_template(template.content)
        assert result.errors == [] and result.warnings == [], template.id
        data = yaml.safe_load(template.content)
        kinds = [r["type"] for r in data["resources"].values()]
        assert kinds.count("room") == 1 and 1 <= kinds.count("agent") <= 3
        plan = plan_template(
            template.content,
            {},
            _inputs(data["params"]),
            builtins=_BUILTINS,
            machines=_MACHINES,
            providers=frozenset(provider_ids()),
        )
        assert len(plan.new_agents) == kinds.count("agent"), template.id
        assert {a.machine for a in plan.new_agents} == {"laptop"}
        assert {a.provider for a in plan.new_agents} == {"claude"}
        assert all(
            len(a.instructions.encode()) <= MAX_INSTRUCTIONS_BYTES
            for a in plan.new_agents
        )
        room = RoomSpec.model_validate(yaml.safe_load(plan.document)["room"])
        assert sorted(room.agents) == sorted(a.name for a in plan.new_agents)
        assert room.users == ["{$creator}"] and room.bridge == "{bridge}"
        assert room.instructions
        # Every official room is private, in Switch and on its messaging app.
        assert room.channel_type == "channel_private", template.id
        assert room.read_visibility in (None, "private"), template.id


def test_room_template_runs_without_bridge():
    """Templates with optional bridge param should plan successfully when bridge is omitted."""
    incident_template = next(
        t for t in _rooms() if t.id == "official:incident-war-room"
    )

    inputs = {
        "provider": "claude",
        "machine": "laptop",
        "incident": "API latency spike",
        "severity": "SEV1 - Critical",
    }

    plan = plan_template(
        incident_template.content,
        {},
        inputs,
        builtins=_BUILTINS,
        machines=_MACHINES,
        providers=frozenset(provider_ids()),
    )

    assert len(plan.new_agents) == 3
    assert {a.machine for a in plan.new_agents} == {"laptop"}
    assert {a.provider for a in plan.new_agents} == {"claude"}

    room = RoomSpec.model_validate(yaml.safe_load(plan.document)["room"])
    assert sorted(room.agents) == sorted(a.name for a in plan.new_agents)
    assert room.instructions


def test_pr_review_express_template_wires_github_read_skill_doc_and_triggers():
    template = next(t for t in _rooms() if t.id == "official:pr-review-express")
    plan = plan_template(
        template.content,
        {},
        {
            "provider": "claude",
            "machine": "laptop",
            "repo": "acme/payments-api",
            "bridge": "Slack",
            "protected_paths": "billing/",
        },
        builtins=_BUILTINS,
        machines=_MACHINES,
        providers=frozenset(provider_ids()),
    )
    assert len(plan.new_agents) == 1
    agent = plan.new_agents[0]
    assert len(agent.connections) == 1
    assert agent.connections[0].service == "github"
    assert agent.connections[0].access == "read"
    assert agent.connections[0].repositories == ["acme/payments-api"]
    assert [s["name"] for s in agent.skills] == ["pr-review-express"]

    room = RoomSpec.model_validate(yaml.safe_load(plan.document)["room"])
    assert [d.name for d in room.docs] == ["PR Queue"]
    assert room.triggers is not None
    assert [(r.agent, r.pattern) for r in room.triggers.url_patterns] == [
        (agent.name, "github_pr")
    ]
    assert [(r.agent, r.emojis) for r in room.triggers.reactions] == [
        (agent.name, ["eyes", "stop", "thread"])
    ]


def test_a_room_template_the_catalogue_does_not_name_fails_loud(tmp_path, monkeypatch):
    (tmp_path / "a.yaml").write_text("version: 2\n")
    (tmp_path / "catalogue.yaml").write_text("a: {name: A}\n")
    monkeypatch.setattr(official, "_ROOMS", tmp_path)
    monkeypatch.setattr(official, "_CATALOGUE", tmp_path / "catalogue.yaml")
    with pytest.raises(RuntimeError, match="no name or no description"):
        official._room_templates.__wrapped__()
    (tmp_path / "catalogue.yaml").write_text("a: {name: A, description: D}\n")
    with pytest.raises(RuntimeError, match="'a' the use case None; it takes one of"):
        official._room_templates.__wrapped__()
    (tmp_path / "catalogue.yaml").write_text(
        "a: {name: A, description: D, use_case: finance}\n"
    )
    with pytest.raises(RuntimeError, match="'a' the use case 'finance'"):
        official._room_templates.__wrapped__()
    (tmp_path / "catalogue.yaml").write_text(
        "a: {name: A, description: D, use_case: ops}\n"
    )
    assert official._room_templates.__wrapped__()[0].use_case == "ops"
    (tmp_path / "b.yaml").write_text("version: 2\n")
    with pytest.raises(RuntimeError, match=r"one side only: \['b'\]"):
        official._room_templates.__wrapped__()
