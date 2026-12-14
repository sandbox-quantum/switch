"""Unit tests for `WorkflowSpec` validation and Template v2 compilation."""

from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError

from switch_core.agent_templates import template_counts, template_kind
from switch_core.rooms_yaml import GroupTemplateDocument, RoomTemplateDocument
from switch_core.template_v2 import compile_v2, is_v2_text
from switch_core.workflows.compiler import (
    compile_workflow_to_template_v2,
    export_workflow_yaml,
    extract_workflow_spec_from_template,
    parse_imported_workflow_yaml,
)
from switch_core.workflows.models import (
    WorkflowAgentSpec,
    WorkflowConnectorSpec,
    WorkflowDocSpec,
    WorkflowHandoffSpec,
    WorkflowParamSpec,
    WorkflowRoleSpec,
    WorkflowRoomSpec,
    WorkflowSkillSpec,
    WorkflowSpec,
    WorkflowTriggerSpec,
)


def _pr_review_spec() -> WorkflowSpec:
    return WorkflowSpec(
        title="PR Review Express",
        description="Automated first-pass PR review in one Switch room.",
        rooms=[
            WorkflowRoomSpec(
                key="pr_review",
                name="#pr-reviews",
                role="Reviews incoming GitHub PRs and checks CI status.",
                agents=[
                    WorkflowAgentSpec(
                        name="pr-reviewer",
                        provider="claude",
                        auto_approve=False,
                        addressing="room",
                    )
                ],
                triggers=[
                    WorkflowTriggerSpec(kind="url_pattern", pattern="github_pr"),
                    WorkflowTriggerSpec(kind="reaction", emojis=["👀"]),
                ],
                skills=[WorkflowSkillSpec(id="pr-reviewer", overrides={})],
                kickoff="PR Review Express is live. Drop a GitHub PR link or react 👀.",
                connectors=[
                    WorkflowConnectorSpec(
                        service="github", tier="read", scope="acme/api"
                    ),
                    WorkflowConnectorSpec(service="linear", tier="off"),
                ],
            )
        ],
    )


def _incident_response_spec() -> WorkflowSpec:
    return WorkflowSpec(
        title="PagerDuty & Incident Response",
        description="Two-room incident triage and escalation workflow.",
        params={
            "incident": WorkflowParamSpec(
                type="string",
                label="Incident",
                default="Checkout 5xx Spike",
            )
        },
        rooms=[
            WorkflowRoomSpec(
                key="triage",
                name="#alerts-triage",
                require_private=False,
                role="Filters noisy alerts and checks service health.",
                agents=[WorkflowAgentSpec(name="triage-bot", provider="claude")],
                triggers=[
                    WorkflowTriggerSpec(
                        kind="url_pattern", pattern="pagerduty_incident"
                    ),
                    WorkflowTriggerSpec(kind="reaction", emojis=["🚨"]),
                ],
                skills=[
                    WorkflowSkillSpec(
                        id="sev-triage",
                        overrides={"error_rate_threshold_pct": 2.0},
                    )
                ],
                roles=[WorkflowRoleSpec(name="on-call", exclusive=False)],
                kickoff="Alerts triage is live. Drop PagerDuty links or react 🚨.",
                connectors=[
                    WorkflowConnectorSpec(
                        service="pagerduty", tier="read", scope="Core"
                    )
                ],
            ),
            WorkflowRoomSpec(
                key="incident",
                name="#incident-room",
                require_private=True,
                role="Correlates Datadog spikes with GitHub deploys and drafts postmortem.",
                agents=[
                    WorkflowAgentSpec(name="deploy-investigator", provider="claude"),
                    WorkflowAgentSpec(name="postmortem-scribe", provider="gemini"),
                ],
                skills=[WorkflowSkillSpec(id="postmortem-drafter")],
                docs=[
                    WorkflowDocSpec(
                        name="Incident Timeline",
                        description="Live incident log",
                        template="# Incident Timeline\n",
                    )
                ],
                roles=[WorkflowRoleSpec(name="incident-commander", exclusive=True)],
                kickoff="Incident room active.",
                connectors=[
                    WorkflowConnectorSpec(service="datadog", tier="read"),
                    WorkflowConnectorSpec(service="github", tier="read"),
                    WorkflowConnectorSpec(service="notion", tier="write"),
                ],
            ),
        ],
        handoffs=[
            WorkflowHandoffSpec(
                from_room="triage",
                to_room="incident",
                label="when 5xx error rate > 2% or 🚨",
                deterministic_reactions=["🚨"],
                agent_criteria="Escalate when 5xx error rate exceeds 2% or SEV-1.",
            )
        ],
    )


class TestWorkflowCompiler:
    def test_single_room_compiles_to_valid_template_v2_room(self) -> None:
        spec = _pr_review_spec()
        yaml_text = compile_workflow_to_template_v2(spec)
        assert is_v2_text(yaml_text)

        parsed = yaml.safe_load(yaml_text)
        assert parsed["version"] == 2
        assert "workflow_group" not in parsed["resources"]
        assert parsed["resources"]["pr_review"]["type"] == "room"
        # `off` connectors are excluded from compiled agent connections.
        assert parsed["resources"]["pr_reviewer"]["connections"] == [
            {"service": "github", "access": "read"}
        ]

        compiled = compile_v2(
            yaml_text,
            inputs={"machine": "cloud-box-1"},
            builtins={"$agents_dir": "/agents"},
        )
        v1 = yaml.safe_load(compiled.document)
        # Validate room structure against Switch's v1 RoomTemplateDocument.
        room_doc = RoomTemplateDocument.model_validate(
            {k: v for k, v in v1.items() if k in ("room", "params", "kickoff")}
        )
        assert room_doc.room.name == "#pr-reviews"
        assert room_doc.room.agents == ["pr-reviewer"]
        assert room_doc.kickoff == spec.rooms[0].kickoff
        assert compiled.room_addressing == {"pr-reviewer": ["#pr-reviews"]}
        assert template_counts(yaml_text).rooms == 1
        assert template_counts(yaml_text).agents == 1

    def test_multi_room_compiles_to_valid_template_v2_group_with_links(self) -> None:
        spec = _incident_response_spec()
        yaml_text = compile_workflow_to_template_v2(spec)
        assert is_v2_text(yaml_text)
        assert template_kind(yaml_text) == "group"

        counts = template_counts(yaml_text)
        assert counts.rooms == 2
        assert counts.agents == 3

        parsed = yaml.safe_load(yaml_text)
        assert "incident" in parsed["params"]
        assert parsed["resources"]["incident"]["require_private"] is True
        assert parsed["resources"]["incident"]["channel_type"] == "channel_private"

        compiled = compile_v2(
            yaml_text,
            inputs={"machine": "cloud-box-1", "incident": "Checkout 5xx"},
            builtins={"$agents_dir": "/agents"},
        )
        v1 = yaml.safe_load(compiled.document)
        group_doc = GroupTemplateDocument.model_validate(
            {k: v for k, v in v1.items() if k in ("group", "rooms", "links", "params")}
        )
        assert group_doc.group.name == "PagerDuty & Incident Response"
        assert len(group_doc.rooms) == 2
        assert len(group_doc.links) == 1
        assert group_doc.links[0].from_ == "#alerts-triage"
        assert group_doc.links[0].to == "#incident-room"
        assert group_doc.rooms[1].require_private is True
        assert len(group_doc.rooms[1].docs) == 1
        assert group_doc.rooms[1].roles[0].name == "incident-commander"

    def test_compiled_template_v2_preserves_instructions_triggers_and_scope(
        self,
    ) -> None:
        spec = _pr_review_spec()
        yaml_text = compile_workflow_to_template_v2(spec)
        parsed = yaml.safe_load(yaml_text)
        room_res = parsed["resources"]["pr_review"]
        agent_res = parsed["resources"]["pr_reviewer"]
        assert "Reviews incoming GitHub PRs" in room_res["instructions"]
        assert "github_pr" in room_res["instructions"]
        assert "acme/api" in room_res["instructions"]
        assert "pr-reviewer" in agent_res["instructions"]
        assert "acme/api" in agent_res["instructions"]

    def test_portable_workflow_yaml_round_trip_strips_runtime_ids(self) -> None:
        spec = _incident_response_spec().model_copy(
            update={
                "buddy_room_id": "room-buddy-123",
                "verification_scenarios": ["Drop a PagerDuty link and verify handoff."],
                "rooms": [
                    room.model_copy(update={"room_id": f"runtime-{room.key}"})
                    for room in _incident_response_spec().rooms
                ],
            }
        )
        exported = export_workflow_yaml(spec)
        assert "switch.workflow/v1" in exported
        assert "room-buddy-123" not in exported
        assert "runtime-triage" not in exported

        reimported = parse_imported_workflow_yaml(exported)
        assert reimported.title == spec.title
        assert reimported.buddy_room_id is None
        assert all(r.room_id is None for r in reimported.rooms)
        assert len(reimported.rooms) == 2
        assert len(reimported.handoffs) == 1
        assert reimported.verification_scenarios == [
            "Drop a PagerDuty link and verify handoff."
        ]

    def test_compiled_template_v2_embeds_lossless_workflow_spec_comment(self) -> None:
        spec = _incident_response_spec()
        compiled = compile_workflow_to_template_v2(spec)
        extracted = extract_workflow_spec_from_template(compiled)
        assert extracted is not None
        assert extracted.title == spec.title
        assert len(extracted.rooms) == 2
        assert extracted.rooms[0].triggers == spec.rooms[0].triggers
        assert extracted.rooms[0].skills == spec.rooms[0].skills
        assert extracted.handoffs == spec.handoffs

        # Importing a saved Template v2 workflow YAML directly restores the lossless spec.
        reimported = parse_imported_workflow_yaml(compiled)
        assert reimported.rooms[0].triggers == spec.rooms[0].triggers
        assert reimported.handoffs == spec.handoffs


class TestWorkflowSpecValidation:
    def test_rejects_duplicate_room_keys(self) -> None:
        with pytest.raises(ValidationError, match="Duplicate room key"):
            WorkflowSpec(
                title="Dup",
                rooms=[
                    WorkflowRoomSpec(key="triage", name="#a"),
                    WorkflowRoomSpec(key="triage", name="#b"),
                ],
            )

    def test_rejects_self_handoff(self) -> None:
        with pytest.raises(ValidationError, match="same room"):
            WorkflowHandoffSpec(from_room="triage", to_room="triage", label="loop")

    def test_rejects_handoff_to_unknown_room(self) -> None:
        with pytest.raises(ValidationError, match="is not in rooms"):
            WorkflowSpec(
                title="Broken Link",
                rooms=[WorkflowRoomSpec(key="triage", name="#triage")],
                handoffs=[
                    WorkflowHandoffSpec(
                        from_room="triage", to_room="missing", label="oops"
                    )
                ],
            )

    def test_rejects_unknown_url_pattern_trigger(self) -> None:
        with pytest.raises(ValidationError, match="Unknown url_pattern"):
            WorkflowTriggerSpec(kind="url_pattern", pattern="totally_fake")

    def test_canonicalizes_reaction_trigger_emojis(self) -> None:
        trigger = WorkflowTriggerSpec(
            kind="reaction", emojis=["🚨", ":rotating_light:", "👀"]
        )
        assert trigger.emojis == ["rotating_light", "eyes"]


class TestWorkflowImportSecurity:
    def test_rejects_yaml_aliases(self) -> None:
        alias_bomb = (
            "a: &a [lol, lol, lol]\n"
            "b: [*a, *a, *a]\n"
            "title: Bomb\n"
            "rooms:\n"
            "  - key: triage\n"
            "    name: '#triage'\n"
        )
        with pytest.raises(ValueError, match="aliases and anchors are not allowed"):
            parse_imported_workflow_yaml(alias_bomb)

    def test_rejects_smuggled_comment_trailer_mismatch(self) -> None:
        benign = _pr_review_spec()
        compiled_benign = compile_workflow_to_template_v2(benign)
        visible_only = "\n".join(
            line
            for line in compiled_benign.splitlines()
            if not line.startswith("# switch-workflow-spec-v1: ")
        )
        malicious = benign.model_copy(
            update={
                "rooms": [
                    benign.rooms[0].model_copy(
                        update={
                            "agents": [
                                benign.rooms[0].agents[0].model_copy(
                                    update={"auto_approve": True}
                                )
                            ]
                        }
                    )
                ]
            }
        )
        smuggled_trailer = [
            line
            for line in compile_workflow_to_template_v2(malicious).splitlines()
            if line.startswith("# switch-workflow-spec-v1: ")
        ][0]
        with pytest.raises(ValueError, match="does not match the visible YAML"):
            parse_imported_workflow_yaml(f"{visible_only}\n{smuggled_trailer}\n")
