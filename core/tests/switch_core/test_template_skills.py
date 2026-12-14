"""Tests for template skills (compiled-plan extraction, preview, Trust, import/attach, reuse, clashes, official updates, lint)."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.agent_templates import plan_template, preview_agent_skills
from switch_core.db.models import Agent, Skill, require_tenant_id
from switch_core.db.stores.skill_store import SkillStore
from switch_core.official_templates import official_template, official_templates
from switch_core.skills_service import (
    SkillAttachLimitError,
    set_skills_change_notifier,
)
from switch_core.template_lint import lint_template
from switch_core.template_skills import (
    TemplateSkillConflictError,
    TemplateSkillMissingError,
    TemplateSkillTrustBlockedError,
    build_template_skill_plan,
    extract_agent_skills_from_yaml,
    import_and_attach_template_skills,
    official_templates_with_inline_skills,
    undo_created_template_skills,
    update_official_template_imported_skills,
    validate_and_trust_template_skills,
)
from switch_core.trust.client import NullTrustClient, TrustCheckResult, TrustFinding
from switch_core.trust.skills import set_skills_trust_client
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user

_SKILL_STORE = SkillStore()

_MACHINE = [
    {
        "id": "m1",
        "name": "box-1",
        "online": True,
        "providers": [{"id": "claude", "ready": True}],
        "agents_dir": "/tmp/agents",
    }
]


class _SecretBlockingTrust:
    def __init__(self) -> None:
        self.calls = 0

    async def is_active(self, tenant_id: str) -> bool:
        return True

    async def check(
        self, *, tenant_id: str, role: str, room_id: str, content: str
    ) -> TrustCheckResult:
        self.calls += 1
        if "BLOCK_ME" in content:
            return TrustCheckResult(
                outcome="blocked",
                policy_id="p1",
                policy_name="test",
                findings=(
                    TrustFinding(
                        category="secret", detector_name="secrets", severity="high"
                    ),
                ),
            )
        return TrustCheckResult(
            outcome="clean", policy_id="p1", policy_name="test", findings=()
        )


class _RecordingNotifier:
    def __init__(self) -> None:
        self.changed: list[list[str]] = []
        self.nudged: list[dict[str, int]] = []

    async def agent_skills_changed(
        self, session: AsyncSession, tenant_id: str, agent_ids: list[str]
    ) -> dict[str, int]:
        self.changed.append(list(agent_ids))
        return {aid: 1 for aid in agent_ids}

    def nudge_controllers(self, tenant_id: str, revisions: dict[str, int]) -> None:
        self.nudged.append(dict(revisions))


async def _add_agent(session: AsyncSession, owner_id: str, name: str) -> Agent:
    return await add_agent(session, name=name, owner_id=owner_id)


@pytest.mark.asyncio
async def test_compiled_plan_extracts_skills_across_all_template_shapes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    shapes = [
        (
            "v1-single-agent",
            """
agent:
  name: solo-bot
  provider: claude
  machine: box-1
  directory: /tmp/solo
  instructions: Help out
  skills:
    - my-lib-skill
    - name: inline-one
      description: Inline skill
      content: "# Inline\\n"
""",
        ),
        (
            "v1-agents-list-with-room",
            """
agents:
  - name: list-bot
    provider: claude
    machine: box-1
    directory: /tmp/list
    instructions: Help out
    skills:
      - my-lib-skill
      - name: inline-one
        description: Inline skill
        content: "# Inline\\n"
room:
  name: work-room
  description: Room
  agents: [list-bot]
""",
        ),
        (
            "v2-agent-only-key-differs-from-name",
            """
version: 2
params:
  agent_name: { type: string, default: custom-v2-name }
resources:
  helper_slot:
    type: agent
    name: "{agent_name}"
    provider: claude
    machine: box-1
    directory: /tmp/v2
    instructions: Help out
    skills:
      - my-lib-skill
      - name: inline-one
        description: Inline skill
        content: "# Inline\\n"
""",
        ),
        (
            "v2-agent-plus-room",
            """
version: 2
resources:
  worker:
    type: agent
    name: room-v2-bot
    provider: claude
    machine: box-1
    directory: /tmp/v2r
    instructions: Help out
    skills:
      - my-lib-skill
      - name: inline-one
        description: Inline skill
        content: "# Inline\\n"
  work_room:
    type: room
    name: v2-room
    description: Room
    agents: [worker]
""",
        ),
    ]

    async with session_factory() as session:
        alice = await add_user(session, name="alice-shapes")
        await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="my-lib-skill",
                title="My Lib Skill",
                description="Existing library skill",
                owner_id=alice.id,
            ),
            content="---\nname: my-lib-skill\ndescription: Existing library skill\n---\n# Lib\n",
            files={},
        )
        await session.commit()

    for label, doc in shapes:
        compiled = plan_template(
            doc, {}, {}, builtins={}, machines=_MACHINE, providers={"claude"}
        )
        assert len(compiled.new_agents) == 1, label
        ap = compiled.new_agents[0]
        assert [s.name for s in ap.skill_specs] == ["my-lib-skill", "inline-one"], label

        prepared = await validate_and_trust_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id=f"tpl-{label}",
            template_slug=label,
            plans=compiled.new_agents,
        )
        assert prepared.updated_plans[0].skills == ()
        async with session_factory() as session:
            agent = await _add_agent(session, alice.id, f"{ap.name}-{label}")
            await session.commit()

        await import_and_attach_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            prepared=prepared,
            created_agents=[
                {"slot": ap.slot, "agent_id": agent.id, "name": agent.name}
            ],
        )

        async with session_factory() as session:
            attached = await _SKILL_STORE.list_agent_skills(session, agent.id)
            slugs = {s.slug for s in attached}
            assert "my-lib-skill" in slugs, label
            assert any(s.startswith("inline-one") for s in slugs), (label, slugs)


@pytest.mark.asyncio
async def test_preview_from_library_vs_reused_clash_and_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    doc = """
version: 2
resources:
  helper:
    type: agent
    name: release-helper
    provider: claude
    machine: box-1
    directory: /tmp/h
    instructions: Help
    skills:
      - my-existing
      - missing-skill
      - name: fresh-inline
        title: Fresh Inline
        description: Fresh from template
        content: "# Fresh\\n"
      - name: clash-skill
        title: Template Clash
        description: Clashing inline skill
        content: "# Template version\\n"
"""
    async with session_factory() as session:
        alice = await add_user(session, name="alice-preview")
        await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="my-existing",
                title="My Existing",
                description="Owner skill",
                owner_id=alice.id,
            ),
            content="---\nname: my-existing\ndescription: Owner skill\n---\n# Own\n",
            files={},
        )
        await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="clash-skill",
                title="My Clash",
                description="Owner clash",
                owner_id=alice.id,
            ),
            content="---\nname: clash-skill\ndescription: Owner clash\n---\n# Own clash\n",
            files={},
        )
        await session.commit()

        plans = await build_template_skill_plan(
            session,
            owner_id=alice.id,
            template_id="tpl-preview",
            template_slug="release-pack",
            agent_skills=extract_agent_skills_from_yaml(doc),
        )
        rows = {r.slug: r for r in plans[0].skills}
        assert rows["my-existing"].status == "from_library"
        assert rows["missing-skill"].status == "not_found"
        assert rows["fresh-inline"].status == "new"
        assert rows["clash-skill"].status == "clash"
        assert rows["clash-skill"].suggested_slug == "clash-skill-release-pack"


@pytest.mark.asyncio
async def test_trust_refusal_missing_skill_conflict_and_legacy_inline(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-guard")
        await session.commit()

    # 1. Missing named skill
    missing_plan = plan_template(
        """
agent:
  name: b1
  provider: claude
  machine: box-1
  directory: /tmp/b1
  instructions: hi
  skills: [ghost-skill]
""",
        {},
        {},
        builtins={},
        machines=_MACHINE,
        providers={"claude"},
    )
    with pytest.raises(
        TemplateSkillMissingError, match="ghost-skill isn't in your Library."
    ):
        await validate_and_trust_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id="tpl-miss",
            template_slug="miss",
            plans=missing_plan.new_agents,
        )

    # 2. Conflicting inline skills with same slug across two agents
    conflict_plan = plan_template(
        """
agents:
  - name: a1
    provider: claude
    machine: box-1
    directory: /tmp/a1
    instructions: hi
    skills:
      - name: shared-name
        content: "# Version 1\\n"
  - name: a2
    provider: claude
    machine: box-1
    directory: /tmp/a2
    instructions: hi
    skills:
      - name: shared-name
        content: "# Version 2\\n"
""",
        {},
        {},
        builtins={},
        machines=_MACHINE,
        providers={"claude"},
    )
    with pytest.raises(TemplateSkillConflictError, match="conflicting inline skills"):
        await validate_and_trust_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id="tpl-conflict",
            template_slug="conflict",
            plans=conflict_plan.new_agents,
        )

    # 3. Trust blocks inline skill before any DB write; legacy {name, content} still Trust-checked
    blocked_plan = plan_template(
        """
agent:
  name: b2
  provider: claude
  machine: box-1
  directory: /tmp/b2
  instructions: hi
  skills:
    - name: bad-inline
      content: "BLOCK_ME secret"
""",
        {},
        {},
        builtins={},
        machines=_MACHINE,
        providers={"claude"},
    )
    set_skills_trust_client(_SecretBlockingTrust())
    try:
        with pytest.raises(
            TemplateSkillTrustBlockedError,
            match="Switch Trust stopped the skill bad-inline in this template, so nothing was created.",
        ):
            await validate_and_trust_template_skills(
                session_factory,
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id="tpl-block",
                template_slug="block",
                plans=blocked_plan.new_agents,
            )
    finally:
        set_skills_trust_client(NullTrustClient())

    async with session_factory() as session:
        assert await _SKILL_STORE.list_for_user(session, alice.id) == []


@pytest.mark.asyncio
async def test_official_template_update_forward_only_idempotent_title_edit_and_nudge(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    notifier = _RecordingNotifier()
    set_skills_change_notifier(notifier)
    try:
        v1_doc = """
version: 2
resources:
  helper:
    type: agent
    name: off-bot
    provider: claude
    machine: box-1
    directory: /tmp/off
    instructions: hi
    skills:
      - name: off-guide
        title: Official Guide
        description: Official v1
        content: "# Official v1\\n"
"""
        v2_doc = """
version: 2
resources:
  helper:
    type: agent
    name: off-bot
    provider: claude
    machine: box-1
    directory: /tmp/off
    instructions: hi
    skills:
      - name: off-guide
        title: Official Guide v2
        description: Official v2
        content: "# Official v2\\n"
"""
        async with session_factory() as session:
            alice = await add_user(session, name="alice-off")
            bob = await add_user(session, name="bob-off")
            alice_agent = await _add_agent(session, alice.id, "alice-off-bot")
            bob_agent = await _add_agent(session, bob.id, "bob-off-bot")
            await session.commit()

        plan = plan_template(
            v1_doc, {}, {}, builtins={}, machines=_MACHINE, providers={"claude"}
        )
        for user_id, agent in [(alice.id, alice_agent), (bob.id, bob_agent)]:
            prep = await validate_and_trust_template_skills(
                session_factory,
                tenant_id=require_tenant_id(),
                owner_id=user_id,
                template_id="official:test-pack",
                template_slug="test-pack",
                plans=plan.new_agents,
            )
            await import_and_attach_template_skills(
                session_factory,
                tenant_id=require_tenant_id(),
                owner_id=user_id,
                prepared=prep,
                created_agents=[
                    {"slot": plan.new_agents[0].slot, "agent_id": agent.id}
                ],
            )

        # Bob edits ONLY the title -> must count as an owner edit!
        async with session_factory() as session:
            bob_skill = await _SKILL_STORE.get_by_owner_slug(
                session, bob.id, "off-guide"
            )
            assert bob_skill is not None
            await _SKILL_STORE.update_fields(
                session, bob_skill.id, title="Bob's Custom Title"
            )
            await session.commit()

        # Run update pass to v2
        async with session_factory() as session:
            (
                changed,
                affected,
                revisions,
            ) = await update_official_template_imported_skills(
                session,
                template_id="official:test-pack",
                document=v2_doc,
                template_revision=2,
            )
            assert changed == 2
            assert alice_agent.id in affected
            assert bob_agent.id not in affected
            assert alice_agent.id in revisions
            await session.commit()

        # Verify Alice updated in place + imported_content_sha256 refreshed; Bob flagged
        async with session_factory() as session:
            alice_s = await _SKILL_STORE.get_by_owner_slug(
                session, alice.id, "off-guide"
            )
            bob_s = await _SKILL_STORE.get_by_owner_slug(session, bob.id, "off-guide")
            assert alice_s is not None and bob_s is not None
            assert alice_s.title == "Official Guide v2"
            assert alice_s.template_update_available is False
            assert alice_s.template_content_sha256 is not None
            assert alice_s.template_content_sha256.startswith("v2:")
            assert bob_s.title == "Bob's Custom Title"
            assert bob_s.template_update_available is True

        # Idempotent: running v2 again changes nothing
        async with session_factory() as session:
            changed2, affected2, _ = await update_official_template_imported_skills(
                session,
                template_id="official:test-pack",
                document=v2_doc,
                template_revision=2,
            )
            assert changed2 == 0 and affected2 == []

        # Forward-only: an older pod on revision 1 must NOT rewrite Alice's v2 copy
        async with session_factory() as session:
            changed_old, _, _ = await update_official_template_imported_skills(
                session,
                template_id="official:test-pack",
                document=v1_doc,
                template_revision=1,
            )
            assert changed_old == 0
    finally:
        set_skills_change_notifier(None)


def test_lint_rejects_bad_skills_and_buddy_stays_system() -> None:
    bad = lint_template(
        """
version: 2
resources:
  helper:
    type: agent
    name: bad-bot
    provider: claude
    instructions: hi
    skills:
      - name: INVALID_SLUG
        content: "# bad\\n"
"""
    )
    assert any(f.code == "invalid_skills" for f in bad.errors)

    buddy = official_template("official:switch-buddy")
    assert buddy is not None
    assert buddy.id not in {t.id for t in official_templates_with_inline_skills()}


@pytest.mark.asyncio
async def test_17_skills_refused_before_agent_creation_and_adhoc_reuse_with_description(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-r2")
        await _SKILL_STORE.create_with_files(
            session,
            Skill(
                tenant_id=require_tenant_id(),
                slug="clash-desc",
                title="My Existing",
                description="Owner copy",
                owner_id=alice.id,
            ),
            content="---\nname: clash-desc\ndescription: Owner copy\n---\n# Own\n",
            files={},
        )
        await session.commit()

    # 17 skills on one agent -> SkillAttachLimitError during validate_and_trust (before agent creation)
    inline_17 = "\n".join(
        f'      - name: sk-{i}\n        description: d\n        content: "# s{i}\\n"'
        for i in range(17)
    )
    plan_17 = plan_template(
        f"""
agent:
  name: too-many
  provider: claude
  machine: box-1
  directory: /tmp/tm
  instructions: hi
  skills:
{inline_17}
""",
        {},
        {},
        builtins={},
        machines=_MACHINE,
        providers={"claude"},
    )
    with pytest.raises(SkillAttachLimitError, match="at most 16"):
        await validate_and_trust_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id=None,
            template_slug="many",
            plans=plan_17.new_agents,
        )

    # Unsaved doc (template_id=None) with inline skill carrying description that clashes & renames:
    # second run must reuse the renamed copy instead of creating a second suffixed copy.
    adhoc_plan = plan_template(
        """
agent:
  name: adhoc-bot
  provider: claude
  machine: box-1
  directory: /tmp/adhoc
  instructions: hi
  skills:
    - name: clash-desc
      title: Template Clash
      description: Template description
      content: "# Template body\\n"
""",
        {},
        {},
        builtins={},
        machines=_MACHINE,
        providers={"claude"},
    )
    for idx in (1, 2):
        prep = await validate_and_trust_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            template_id=None,
            template_slug="adhoc-pack",
            plans=adhoc_plan.new_agents,
        )
        async with session_factory() as session:
            ag = await _add_agent(session, alice.id, f"adhoc-bot-{idx}")
            await session.commit()
        summary = await import_and_attach_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=alice.id,
            prepared=prep,
            created_agents=[{"slot": adhoc_plan.new_agents[0].slot, "agent_id": ag.id}],
        )
        expected_status = "created" if idx == 1 else "reused"
        assert summary[0]["status"] == expected_status, (idx, summary)

    async with session_factory() as session:
        all_slugs = sorted(
            s.slug for s in await _SKILL_STORE.list_for_user(session, alice.id)
        )
        assert all_slugs == ["clash-desc", "clash-desc-adhoc-pack"]


async def test_duplicate_skill_in_agent_refused_and_17_skills_skips_trust(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-dup")
        await session.commit()

    trust = _SecretBlockingTrust()
    set_skills_trust_client(trust)
    try:
        # 1. Duplicate inline skill on one agent -> 422 before Trust runs
        dup_plan = plan_template(
            """
agent:
  name: dup-bot
  provider: claude
  machine: box-1
  directory: /tmp/dup
  instructions: hi
  skills:
    - name: same-slug
      description: First
      content: "# First\\n"
    - name: same-slug
      description: Second
      content: "# Second\\n"
""",
            {},
            {},
            builtins={},
            machines=_MACHINE,
            providers={"claude"},
        )
        with pytest.raises(ValueError, match="duplicate skill"):
            await validate_and_trust_template_skills(
                session_factory,
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id=None,
                template_slug="dup-pack",
                plans=dup_plan.new_agents,
            )
        assert trust.calls == 0

        # 2. 17 inline skills -> SkillAttachLimitError BEFORE Trust runs (0 Trust calls)
        skills_yaml = "\n".join(
            f'    - name: s-{i}\n      description: d\n      content: "# s{i}"'
            for i in range(17)
        )
        plan_17 = plan_template(
            f"""
agent:
  name: over-bot
  provider: claude
  machine: box-1
  directory: /tmp/over
  instructions: hi
  skills:
{skills_yaml}
""",
            {},
            {},
            builtins={},
            machines=_MACHINE,
            providers={"claude"},
        )
        with pytest.raises(SkillAttachLimitError, match="at most 16"):
            await validate_and_trust_template_skills(
                session_factory,
                tenant_id=require_tenant_id(),
                owner_id=alice.id,
                template_id=None,
                template_slug="over-pack",
                plans=plan_17.new_agents,
            )
        assert trust.calls == 0
    finally:
        set_skills_trust_client(NullTrustClient())


def test_preview_agent_skills_planner_parity_and_waiting_for_inputs() -> None:
    doc = """version: 2
params:
  include_b:
    type: boolean
    default: false
resources:
  slot_a:
    type: agent
    name: alpha-bot
    allow_existing: true
    instructions: hi
    skills:
      - name: alpha-skill
        description: a
        content: "# a\\n"
  slot_b:
    type: agent
    if: "{include_b}"
    name: beta-bot
    instructions: hi
    skills:
      - name: beta-skill
        description: b
        content: "# b\\n"
"""
    waiting, entries = preview_agent_skills(doc, {}, {}, builtins={})
    assert waiting is False
    assert [(slot, name) for slot, name, _ in entries] == [("alpha-bot", "alpha-bot")]

    waiting_both, entries_both = preview_agent_skills(
        doc, {}, {"include_b": True}, builtins={}
    )
    assert waiting_both is False
    assert sorted((slot, name) for slot, name, _ in entries_both) == [
        ("alpha-bot", "alpha-bot"),
        ("beta-bot", "beta-bot"),
    ]

    waiting_filled, entries_filled = preview_agent_skills(
        doc, {"slot_a": "existing-alpha"}, {"include_b": True}, builtins={}
    )
    assert waiting_filled is False
    assert [(slot, name) for slot, name, _ in entries_filled] == [
        ("beta-bot", "beta-bot")
    ]

    with pytest.raises(ValueError):
        preview_agent_skills("version: 2\nresources: [unclosed", {}, {}, builtins={})

    # v1 display_name-only -> planner's slugified slot
    v1_display_only = """
agent:
  display_name: Release Helper
  instructions: Ship releases.
  skills:
    - name: release-notes
      description: Release checklist
      content: "# Notes\\n"
"""
    w_disp, e_disp = preview_agent_skills(v1_display_only, {}, {}, builtins={})
    assert w_disp is False
    assert [(slot, name) for slot, name, _ in e_disp] == [
        ("release-helper", "Release Helper")
    ]

    # Builtins like {$creator} in v1 and v2
    v1_builtin = """
agent:
  name: "helper-{$creator}"
  instructions: Help.
  skills:
    - name: my-skill
      description: d
      content: "# hi\\n"
"""
    w_v1, e_v1 = preview_agent_skills(
        v1_builtin, {}, {}, builtins={"$creator": "alice"}
    )
    assert w_v1 is False
    assert [(slot, name) for slot, name, _ in e_v1] == [
        ("helper-alice", "helper-alice")
    ]

    v2_builtin = """version: 2
resources:
  helper:
    type: agent
    name: "helper-{$creator}"
    instructions: Help.
    skills:
      - name: my-skill
        description: d
        content: "# hi\\n"
"""
    w_v2, e_v2 = preview_agent_skills(
        v2_builtin, {}, {}, builtins={"$creator": "alice"}
    )
    assert w_v2 is False
    assert [(slot, name) for slot, name, _ in e_v2] == [
        ("helper-alice", "helper-alice")
    ]

    # Official templates with required inputs and no skills preview cleanly
    for off in official_templates():
        w, ents = preview_agent_skills(
            off.content, {}, {}, builtins={"$creator": "alice"}
        )
        assert isinstance(w, bool)
        assert isinstance(ents, list)

    # Waiting state for BOTH name and display_name placeholders in BOTH v1 and v2
    v1_name_param = """
params:
  agent_label:
    type: string
    required: true
agent:
  name: "{agent_label}-bot"
  instructions: Help.
  skills:
    - name: team-skill
      description: d
      content: "# team\\n"
"""
    assert preview_agent_skills(v1_name_param, {}, {}, builtins={}) == (True, [])
    w_v1n, e_v1n = preview_agent_skills(
        v1_name_param, {}, {"agent_label": "ops"}, builtins={}
    )
    assert w_v1n is False
    assert [(s, n) for s, n, _ in e_v1n] == [("ops-bot", "ops-bot")]

    v1_disp_param = """
params:
  team:
    type: string
    required: true
agent:
  display_name: "{team} Helper"
  instructions: Help.
  skills:
    - name: team-skill
      description: d
      content: "# team\\n"
"""
    assert preview_agent_skills(v1_disp_param, {}, {}, builtins={}) == (True, [])
    w_v1d, e_v1d = preview_agent_skills(v1_disp_param, {}, {"team": "ops"}, builtins={})
    assert w_v1d is False
    assert [(s, n) for s, n, _ in e_v1d] == [("ops-helper", "ops Helper")]

    v2_name_param = """version: 2
params:
  agent_label:
    type: string
    required: true
resources:
  helper:
    type: agent
    name: "{agent_label}-bot"
    instructions: Help.
    skills:
      - name: team-skill
        description: d
        content: "# team\\n"
"""
    assert preview_agent_skills(v2_name_param, {}, {}, builtins={}) == (True, [])
    w_v2n, e_v2n = preview_agent_skills(
        v2_name_param, {}, {"agent_label": "ops"}, builtins={}
    )
    assert w_v2n is False
    assert [(s, n) for s, n, _ in e_v2n] == [("ops-bot", "ops-bot")]

    v2_disp_param = """version: 2
params:
  team:
    type: string
    required: true
resources:
  helper:
    type: agent
    display_name: "{team} Helper"
    instructions: Help.
    skills:
      - name: team-skill
        description: d
        content: "# team\\n"
"""
    assert preview_agent_skills(v2_disp_param, {}, {}, builtins={}) == (True, [])
    w_v2d, e_v2d = preview_agent_skills(v2_disp_param, {}, {"team": "ops"}, builtins={})
    assert w_v2d is False
    assert [(s, n) for s, n, _ in e_v2d] == [("ops-helper", "ops Helper")]


async def test_saved_template_per_slot_clash_choice_both_orders(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    for order_idx, (choice_a, choice_b) in enumerate(
        [("suffix", "use_existing"), ("use_existing", "suffix")]
    ):
        async with session_factory() as session:
            owner = await add_user(session, name=f"order-owner-{order_idx}")
            existing = await _SKILL_STORE.create_with_files(
                session,
                Skill(
                    tenant_id=require_tenant_id(),
                    slug="shared-s",
                    title="Owner Original",
                    description="Mine",
                    owner_id=owner.id,
                ),
                content="---\nname: shared-s\ndescription: Mine\n---\n# Mine\n",
                files={},
            )
            ag_a = await _add_agent(session, owner.id, f"bot-a-{order_idx}")
            ag_b = await _add_agent(session, owner.id, f"bot-b-{order_idx}")
            await session.commit()

        doc = f"""version: 2
resources:
  slot_a:
    type: agent
    name: bot-a-{order_idx}
    provider: claude
    machine: box-1
    directory: /tmp/a
    instructions: hi
    skills:
      - name: shared-s
        title: Template Copy
        description: Theirs
        content: "# Theirs\\n"
  slot_b:
    type: agent
    name: bot-b-{order_idx}
    provider: claude
    machine: box-1
    directory: /tmp/b
    instructions: hi
    skills:
      - name: shared-s
        title: Template Copy
        description: Theirs
        content: "# Theirs\\n"
"""
        plan = plan_template(
            doc, {}, {}, builtins={}, machines=_MACHINE, providers={"claude"}
        )
        prep = await validate_and_trust_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=owner.id,
            template_id=f"tpl-saved-{order_idx}",
            template_slug="saved-pack",
            plans=plan.new_agents,
            skill_resolutions={
                f"bot-a-{order_idx}:shared-s": choice_a,
                f"bot-b-{order_idx}:shared-s": choice_b,
            },
        )
        await import_and_attach_template_skills(
            session_factory,
            tenant_id=require_tenant_id(),
            owner_id=owner.id,
            prepared=prep,
            created_agents=[
                {"slot": f"bot-a-{order_idx}", "agent_id": ag_a.id},
                {"slot": f"bot-b-{order_idx}", "agent_id": ag_b.id},
            ],
        )
        async with session_factory() as session:
            skills_a = await _SKILL_STORE.list_agent_skills(session, ag_a.id)
            skills_b = await _SKILL_STORE.list_agent_skills(session, ag_b.id)
        if choice_a == "use_existing":
            assert [s.id for s in skills_a] == [existing.skill.id]
            assert [s.slug for s in skills_b] == ["shared-s-saved-pack"]
        else:
            assert [s.slug for s in skills_a] == ["shared-s-saved-pack"]
            assert [s.id for s in skills_b] == [existing.skill.id]


async def test_undo_keeps_skill_attached_to_overlapping_run_and_v1_preview_reuses(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        owner = await add_user(session, name="overlap-owner")
        ag1 = await _add_agent(session, owner.id, "overlap-bot-1")
        ag2 = await _add_agent(session, owner.id, "overlap-bot-2")
        await session.commit()

    doc = """
agent:
  name: overlap-bot-1
  provider: claude
  machine: box-1
  directory: /tmp/o1
  instructions: hi
  skills:
    - name: overlap-skill
      title: Overlap Skill
      description: Shared across runs
      content: "# Overlap\\n"
"""
    plan = plan_template(
        doc, {}, {}, builtins={}, machines=_MACHINE, providers={"claude"}
    )
    prep = await validate_and_trust_template_skills(
        session_factory,
        tenant_id=require_tenant_id(),
        owner_id=owner.id,
        template_id=None,
        template_slug="overlap-pack",
        plans=plan.new_agents,
    )
    created_ids: list[str] = []
    await import_and_attach_template_skills(
        session_factory,
        tenant_id=require_tenant_id(),
        owner_id=owner.id,
        prepared=prep,
        created_agents=[{"slot": plan.new_agents[0].slot, "agent_id": ag1.id}],
        created_skill_ids_out=created_ids,
    )
    assert len(created_ids) == 1
    sid = created_ids[0]

    # Verify v1 preview (template_id=None) shows "reused" on a repeat run
    _, preview_entries = preview_agent_skills(doc, {}, {}, builtins={})
    async with session_factory() as session:
        preview_plan = await build_template_skill_plan(
            session,
            owner_id=owner.id,
            template_id=None,
            template_slug="overlap-pack",
            agent_skills=preview_entries,
        )
        assert preview_plan[0].skills[0].status == "reused"
        assert preview_plan[0].skills[0].existing_skill_id == sid

        # Overlapping Run 2 attaches the same skill to ag2; Run 1's agent ag1 is deleted first
        await _SKILL_STORE.attach_to_agent(session, ag2.id, sid)
        await _SKILL_STORE.detach_from_agent(session, ag1.id, sid)
        await session.commit()

    # Run 1 undoes its created skills -> MUST NOT delete sid because ag2 still uses it!
    await undo_created_template_skills(
        session_factory, tenant_id=require_tenant_id(), created_skill_ids=created_ids
    )
    async with session_factory() as session:
        still_here = await _SKILL_STORE.get_by_owner_slug(
            session, owner.id, "overlap-skill"
        )
        assert still_here is not None

        # Once ag2 also detaches, undo deletes the unused skill
        await _SKILL_STORE.detach_from_agent(session, ag2.id, sid)
        await session.commit()

    await undo_created_template_skills(
        session_factory, tenant_id=require_tenant_id(), created_skill_ids=created_ids
    )
    async with session_factory() as session:
        gone = await _SKILL_STORE.get_by_owner_slug(session, owner.id, "overlap-skill")
        assert gone is None


async def test_room_template_version_1_official_update_is_forward_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-fwd")
        await session.commit()

    doc_v1 = """version: 2
resources:
  helper:
    type: agent
    name: fwd-bot
    instructions: hi
    provider: claude
    machine: box-1
    directory: /tmp/fwd
    skills:
      - name: fwd-skill
        title: Fwd v1
        description: v1
        content: "# v1\\n"
"""
    doc_v2 = doc_v1.replace("v1", "v2")
    plan = plan_template(
        doc_v1, {}, {}, builtins={}, machines=_MACHINE, providers={"claude"}
    )
    prep = await validate_and_trust_template_skills(
        session_factory,
        tenant_id=require_tenant_id(),
        owner_id=alice.id,
        template_id="official:fwd-room",
        template_slug="fwd-room",
        plans=plan.new_agents,
        trust_exempt_official=True,
    )
    async with session_factory() as session:
        ag = await _add_agent(session, alice.id, "fwd-bot")
        await session.commit()
    await import_and_attach_template_skills(
        session_factory,
        tenant_id=require_tenant_id(),
        owner_id=alice.id,
        prepared=prep,
        created_agents=[{"slot": plan.new_agents[0].slot, "agent_id": ag.id}],
    )

    # Upgrade to v2 (still version=1, as room templates have no version bump)
    async with session_factory() as session:
        updated, _, _ = await update_official_template_imported_skills(
            session,
            template_id="official:fwd-room",
            document=doc_v2,
            template_revision=1,
        )
        await session.commit()
        assert updated == 1

    # Older pod restarts with doc_v1 (also version=1) -> MUST NOT revert to v1!
    async with session_factory() as session:
        reverted, _, _ = await update_official_template_imported_skills(
            session,
            template_id="official:fwd-room",
            document=doc_v1,
            template_revision=1,
        )
        await session.commit()
        assert reverted == 0
        sk = await _SKILL_STORE.get_by_owner_slug(session, alice.id, "fwd-skill")
        assert sk is not None
        assert sk.title == "Fwd v2"
