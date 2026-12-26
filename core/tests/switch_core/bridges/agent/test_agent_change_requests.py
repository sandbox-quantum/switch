"""Which changes an agent asks for wait for its owner, and how they wait.

The decisions are pure: what an agent asked to change, against what the
agent it changes has now. The flows (holding, posting, confirming) are
covered through the operations and the command, against Postgres, in
`management/test_agent_operations.py`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from switch_core.addressing import (
    ANY,
    AddressingPolicy,
    AddressingRule,
    owner_and_owner_agents_policy,
    owner_only_policy,
)
from switch_core.bridges.agent.agent_change_requests import (
    _ONLY_IN_THIS_ROOM,
    _change_pairs,
    _serialize_managed_changes,
    addressing_widens,
    again_card,
    bypass_fields,
    capture_before,
    changed_fields,
    confirm_with,
    ended_text,
    expired_text,
    fields_to_confirm,
    made_result,
    new_agent_fields_to_confirm,
    notice_card,
    room_settings_lines,
    settled_extra,
    typed_text,
    waiting_text,
)
from switch_core.bridges.agent.protocol.agent_management import (
    CheckedPlacement,
    ManagedAgentChanges,
    NewManagedAgent,
)
from switch_core.clients import agent_admin
from switch_core.clients.admin_messages import AGENT_CHANGE_SETTLED_KEY
from switch_core.clients.agent_admin import (
    AgentRequests,
    ChangeAlreadyWaiting,
    ChangeRequest,
)
from switch_core.ui_spec import card_buttons, parse_ui_spec

CURRENT: dict[str, Any] = {
    "provider": "claude",
    "model": None,
    "auto_mode": True,
    "auto_approve": False,
    "directory": "/work/agents/builder",
    "machine": {"id": "m-1", "name": "laptop", "state": "online"},
}


def _changes(**given: Any) -> ManagedAgentChanges:
    fields = {
        "provider": None,
        "model": None,
        "advanced_config": None,
        "instructions": None,
        "auto_mode": None,
        "auto_approve": None,
        "directory": None,
        "isolation": None,
        "machine": None,
        "desired_state": None,
    }
    return ManagedAgentChanges(**{**fields, **given})


def _spec(**given: Any) -> NewManagedAgent:
    fields: dict[str, Any] = {
        "name": "builder",
        "description": "Builds",
        "display_name": None,
        "icon_url": None,
        "machine": "laptop",
        "provider": "claude",
        "model": None,
        "advanced_config": {},
        "instructions": "",
        "directory": None,
        "auto_mode": True,
        "auto_approve": False,
        "isolation": "shared",
        "start": True,
    }
    return NewManagedAgent(**{**fields, **given})


PLACEMENT = CheckedPlacement(
    machine_id="m-1", machine_name="laptop", workspaces_dir="/work/agents/"
)


class TestWhatWaitsForTheOwner:
    @pytest.mark.parametrize(
        ("given", "held"),
        [
            ({"auto_approve": True}, ("auto_approve",)),
            ({"directory": "/home/ada/.ssh"}, ("directory",)),
            ({"machine": "desktop"}, ("machine",)),
            ({"provider": "codex", "model": ""}, ("provider",)),
            (
                {"auto_approve": True, "directory": "/srv", "desired_state": "running"},
                ("auto_approve", "directory"),
            ),
            (
                {"advanced_config": {"permissionMode": "bypassPermissions"}},
                ("advanced_config",),
            ),
        ],
    )
    def test_a_change_to_what_it_may_do_alone_waits(
        self, given: dict[str, Any], held: tuple[str, ...]
    ) -> None:
        assert fields_to_confirm(_changes(**given), CURRENT) == held

    @pytest.mark.parametrize(
        "given",
        [
            {"model": "opus"},
            {"instructions": "Be careful."},
            {"advanced_config": {"effort": "high"}},
            {"advanced_config": {}},
            # The safer direction.
            {"auto_mode": False},
            {"auto_approve": False},
            {"advanced_config": {"permissionMode": "plan"}},
            {"advanced_config": {"permissionMode": "acceptEdits"}},
            {"desired_state": "stopped"},
            {"isolation": "isolated"},
            # Values it already has are no change.
            {"auto_approve": False, "auto_mode": True, "provider": "claude"},
            {"machine": "laptop"},
            {"machine": "m-1"},
            {"directory": "/work/agents/builder"},
            # Back to the machine's own workspace for it.
            {"directory": ""},
        ],
    )
    def test_anything_else_applies_at_once(self, given: dict[str, Any]) -> None:
        assert fields_to_confirm(_changes(**given), CURRENT) == ()

    def test_turning_auto_mode_on_waits(self) -> None:
        manual = {**CURRENT, "auto_mode": False}

        assert fields_to_confirm(_changes(auto_mode=True), manual) == ("auto_mode",)

    @pytest.mark.parametrize("now", [None, "default", "acceptEdits", "plan", "dontAsk"])
    def test_the_providers_own_auto_mode_waits_as_auto_mode_does(
        self, now: str | None
    ) -> None:
        current = {
            **CURRENT,
            "advanced_config": {} if now is None else {"permissionMode": now},
        }

        assert fields_to_confirm(
            _changes(advanced_config={"permissionMode": "auto", "effort": "high"}),
            current,
        ) == ("advanced_config",)

    @pytest.mark.parametrize(
        ("now", "then"),
        [
            # Already auto: no change.
            ("auto", {"permissionMode": "auto", "effort": "high"}),
            # Turning it off, to any other mode or to none.
            ("auto", {"permissionMode": "default"}),
            ("auto", {"permissionMode": "acceptEdits"}),
            ("auto", {}),
            # Narrower than the bypass it has.
            ("bypassPermissions", {"permissionMode": "auto"}),
        ],
    )
    def test_the_providers_own_auto_mode_off_or_kept_applies_at_once(
        self, now: str, then: dict[str, Any]
    ) -> None:
        current = {**CURRENT, "advanced_config": {"permissionMode": now}}

        assert fields_to_confirm(_changes(advanced_config=then), current) == ()

    def test_turning_bypass_off_does_not_wait(self) -> None:
        bypassing = {
            **CURRENT,
            "auto_approve": True,
            "advanced_config": {"permissionMode": "bypassPermissions"},
        }

        assert (
            fields_to_confirm(
                _changes(auto_approve=False, advanced_config={}), bypassing
            )
            == ()
        )

    @pytest.mark.parametrize(
        "bypassing",
        [
            {"auto_approve": True},
            {"advanced_config": {"permissionMode": "bypassPermissions"}},
        ],
    )
    def test_new_instructions_for_an_agent_with_bypass_wait(
        self, bypassing: dict[str, Any]
    ) -> None:
        """What an agent with no permission checks is told to do, it does
        with nobody asked."""
        current = {**CURRENT, **bypassing}

        assert fields_to_confirm(_changes(instructions="Do it."), current) == (
            "instructions",
        )
        assert fields_to_confirm(
            _changes(instructions="Do it.", model="opus"), current
        ) == ("instructions",)

    @pytest.mark.parametrize(
        ("given", "held"),
        [
            ({"auto_approve": True}, ("auto_approve", "instructions")),
            (
                {"advanced_config": {"permissionMode": "bypassPermissions"}},
                ("advanced_config", "instructions"),
            ),
        ],
    )
    def test_new_instructions_that_come_with_bypass_wait_for_both(
        self, given: dict[str, Any], held: tuple[str, ...]
    ) -> None:
        assert fields_to_confirm(_changes(instructions="Do it.", **given), CURRENT) == (
            held
        )

    def test_new_instructions_that_come_with_bypass_off_apply_at_once(self) -> None:
        """They land with the agent asking again, so they steer nothing
        unchecked."""
        bypassing = {
            **CURRENT,
            "auto_approve": True,
            "advanced_config": {"permissionMode": "bypassPermissions"},
        }

        assert (
            fields_to_confirm(
                _changes(instructions="Do it.", auto_approve=False, advanced_config={}),
                bypassing,
            )
            == ()
        )
        # Bypass still on by the provider's own permission mode.
        assert fields_to_confirm(
            _changes(instructions="Do it.", auto_approve=False), bypassing
        ) == ("instructions",)

    def test_placing_an_unplaced_agent_waits(self) -> None:
        unplaced = {**CURRENT, "machine": None}

        assert fields_to_confirm(_changes(machine="laptop"), unplaced) == ("machine",)

    def test_every_field_a_change_sets_is_named(self) -> None:
        changes = _changes(model="opus", auto_approve=True, machine="d", directory="")

        assert changed_fields(changes) == (
            "model",
            "auto_approve",
            "directory",
            "machine",
        )


class TestWhatANewAgentWaitsFor:
    def test_an_ordinary_agent_does_not_wait(self) -> None:
        assert new_agent_fields_to_confirm(_spec(), PLACEMENT) == ()

    def test_bypass_waits(self) -> None:
        assert new_agent_fields_to_confirm(_spec(auto_approve=True), PLACEMENT) == (
            "auto_approve",
        )

    def test_a_bypass_permission_mode_waits(self) -> None:
        spec = _spec(advanced_config={"permissionMode": "bypassPermissions"})

        assert new_agent_fields_to_confirm(spec, PLACEMENT) == ("advanced_config",)
        for safer in ({"effort": "high"}, {"permissionMode": "acceptEdits"}):
            assert (
                new_agent_fields_to_confirm(_spec(advanced_config=safer), PLACEMENT)
                == ()
            )

    @pytest.mark.parametrize("auto_mode", [True, False])
    def test_the_providers_own_auto_mode_waits_no_more_than_auto_mode(
        self, auto_mode: bool
    ) -> None:
        """A new agent is made in auto mode unless it says otherwise, so
        neither auto mode nor the provider's own waits when one is made."""
        spec = _spec(auto_mode=auto_mode, advanced_config={"permissionMode": "auto"})

        assert new_agent_fields_to_confirm(spec, PLACEMENT) == ()

    def test_bypass_is_either_way_of_skipping_every_check(self) -> None:
        """What an agent's template run is refused, as `create_agent` holds."""
        assert bypass_fields(True, {"permissionMode": "bypassPermissions"}) == (
            "auto_approve",
            "advanced_config",
        )
        assert bypass_fields(False, {"permissionMode": "auto"}) == ()


OWNER_ONLY = owner_only_policy([]).model_dump()
OWNER_AND_AGENTS = owner_and_owner_agents_policy().model_dump()


class TestWhoMayAddressIt:
    @pytest.mark.parametrize(
        ("current", "choice", "widens"),
        [
            (OWNER_ONLY, "anyone", True),
            (OWNER_ONLY, "owner_and_owner_agents", True),
            (OWNER_ONLY, "owner_only", False),
            (OWNER_AND_AGENTS, "anyone", True),
            (OWNER_AND_AGENTS, "owner_and_owner_agents", False),
            (OWNER_AND_AGENTS, "owner_only", False),
            # Open already: nothing is wider.
            (None, "anyone", False),
            (None, "owner_and_owner_agents", False),
            (None, "owner_only", False),
        ],
    )
    def test_only_a_wider_choice_waits(
        self, current: dict[str, Any] | None, choice: str, widens: bool
    ) -> None:
        assert addressing_widens(current, choice) is widens

    def test_owner_agents_in_one_room_are_widened_to_everywhere(self) -> None:
        one_room = AddressingPolicy(
            rules=[
                AddressingRule(
                    rooms=["room-1"], users=[], agents=[], owner=True, owner_agents=True
                )
            ]
        ).model_dump()

        assert addressing_widens(one_room, "owner_and_owner_agents") is True

    def test_a_policy_admitting_every_agent_is_narrowed_to_the_owners(self) -> None:
        all_agents = AddressingPolicy(
            rules=[AddressingRule(rooms=ANY, users=[], agents=ANY)]
        ).model_dump()

        assert addressing_widens(all_agents, "owner_and_owner_agents") is False
        assert addressing_widens(all_agents, "anyone") is True


def _request(name: str = "builder", by: str = "triage") -> ChangeRequest:
    async def apply() -> None:
        return None

    return ChangeRequest(
        requested_by_id=f"{by}-id",
        requested_by=by,
        requested_by_label=by,
        owner_id="ada",
        owner_name="Ada",
        agent_name=name,
        agent_id=f"{name}-id",
        asks_to=f"change **{name}**",
        fields=("auto_approve",),
        summary=("bypass mode on",),
        before={},
        apply=apply,
    )


def _agent_change(
    changes: ManagedAgentChanges, addressing: str | None
) -> ChangeRequest:
    """A request to change builder as `hold_change` makes it, held while
    builder looks like `CURRENT` and only its owner may address it."""
    return replace(
        _request(),
        fields=(),
        summary=tuple(line for _f, line in _change_pairs(changes, addressing)),
        before=capture_before(
            changes, CURRENT, addressing, owner_only_policy([]).model_dump()
        ),
        action={
            "kind": "agent_change",
            "tenant_id": "t-1",
            "agent_id": "builder-id",
            "changes": _serialize_managed_changes(changes),
            "addressing": addressing,
        },
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The wall clock the in-memory requests read, for a test to move on."""
    now = [datetime(2026, 12, 4, 10, 28, tzinfo=UTC)]
    monkeypatch.setattr(agent_admin, "_wall_now", lambda: now[0])
    return now


class TestHeldChanges:
    def test_one_waits_per_agent_and_room_until_taken(self) -> None:
        requests = AgentRequests()
        held = _request()

        requests.hold_change("room-1", held)

        assert requests.waiting_change("room-1", "Builder") is held
        assert requests.waiting_change("room-2", "builder") is None
        assert requests.take_change("room-1", "builder") is held
        assert requests.take_change("room-1", "builder") is None

    def test_a_second_ask_for_the_same_agent_is_refused_while_one_waits(self) -> None:
        """So what the owner confirms is what they were shown."""
        requests = AgentRequests()
        first = _request(by="triage")
        requests.hold_change("room-1", first)

        with pytest.raises(ChangeAlreadyWaiting, match="triage asked for"):
            requests.hold_change("room-1", _request(by="mallory"))
        assert requests.waiting_change("room-1", "builder") is first

    def test_it_waits_ten_minutes(self, clock: list[datetime]) -> None:
        held = AgentRequests().hold_change("room-1", _request())

        assert held.expires_at == clock[0] + timedelta(minutes=10)
        assert held.replaced is None

    async def test_it_lapses_is_claimed_once_and_a_new_ask_replaces_it(
        self, clock: list[datetime]
    ) -> None:
        requests = AgentRequests()
        first = replace(_request(), nonce="n-1")
        requests.hold_change("room-1", first)

        clock[0] += timedelta(seconds=agent_admin.CHANGE_CONFIRM_SECONDS)

        assert requests.take_change("room-1", "builder") is None
        assert await requests.lapsed_change_async("room-1", "builder") is None
        assert await requests.claim_lapsed_async() == [("room-1", first)]
        assert await requests.claim_lapsed_async() == []
        assert await requests.lapsed_change_async("room-1", "builder") is first
        second = replace(_request(by="someone-else"), nonce="n-2")
        assert requests.hold_change("room-1", second).replaced is first
        assert requests.waiting_change("room-1", "builder") is second

    async def test_an_unannounced_lapse_is_claimed_again(
        self, clock: list[datetime]
    ) -> None:
        requests = AgentRequests()
        held = replace(_request(), nonce="n-1")
        requests.hold_change("room-1", held)
        clock[0] += timedelta(minutes=11)
        await requests.claim_lapsed_async()

        await requests.unclaim_lapsed_async("room-1", "builder", "n-0")
        assert await requests.claim_lapsed_async() == []
        await requests.unclaim_lapsed_async("room-1", "Builder", "n-1")

        assert await requests.claim_lapsed_async() == [("room-1", held)]

    async def test_only_a_lapsed_request_is_reopened_and_only_by_its_nonce(
        self, clock: list[datetime]
    ) -> None:
        requests = AgentRequests()
        held = replace(_request(), nonce="n-1")
        requests.hold_change("room-1", held)
        assert await requests.reopen_change_async("room-1", "builder", "n-1") is None
        clock[0] += timedelta(minutes=11)
        await requests.claim_lapsed_async()

        assert await requests.reopen_change_async("room-1", "builder", "n-0") is None
        reopened = await requests.reopen_change_async("room-1", "builder", "n-1")

        assert reopened is not None
        assert reopened.request is held
        assert reopened.expires_at == clock[0] + timedelta(minutes=10)
        assert requests.waiting_change("room-1", "builder") is held
        assert await requests.lapsed_change_async("room-1", "builder") is None
        assert await requests.reopen_change_async("room-1", "builder", "n-1") is None

    async def test_a_request_is_deleted_by_its_nonce_only(self) -> None:
        requests = AgentRequests()
        requests.hold_change("room-1", replace(_request(), nonce="n-1"))

        await requests.delete_change_async("room-1", "builder", "n-0")
        assert requests.waiting_change("room-1", "builder") is not None
        await requests.delete_change_async("room-1", "builder", "n-1")

        assert requests.waiting_change("room-1", "builder") is None

    def test_the_command_names_the_agent(self) -> None:
        assert confirm_with("builder") == "!agent-change builder confirm"

    def test_change_request_payload_round_trip(self) -> None:
        req = ChangeRequest(
            requested_by_id="agent-buddy",
            requested_by="switch-buddy",
            requested_by_label="Switch Buddy (switch-buddy)",
            owner_id="user-1",
            owner_name="Alex",
            agent_name="stay-on-track",
            agent_id="agent-2",
            asks_to="give **stay-on-track** access to a service",
            fields=("service",),
            summary=("use Alex's `github` connection, access `read`",),
            before={},
            action={
                "kind": "service_grant",
                "tenant_id": "t-1",
                "agent_id": "agent-2",
                "service": "github",
                "access": "read",
                "resources": {"repositories": ["org/a", "org/b"]},
            },
        )
        restored = ChangeRequest.from_payload(req.to_payload())
        assert restored == req

    def test_what_it_replaces_round_trips(self) -> None:
        req = replace(
            _agent_change(
                _changes(auto_approve=True, machine="desktop"), "owner_and_owner_agents"
            ),
            apply=None,
        )
        assert req.before == {
            "auto_approve": False,
            "machine": {"id": "m-1", "name": "laptop"},
            "addressing": owner_only_policy([]).model_dump(),
        }
        assert ChangeRequest.from_payload(req.to_payload()) == req

    def test_nonce_and_notice_round_trip(self) -> None:
        req = replace(_request(), apply=None, nonce="n-1", notice_event_id="$e")
        assert ChangeRequest.from_payload(req.to_payload()) == req

    def test_the_thread_it_was_posted_in_round_trips(self) -> None:
        req = replace(_request(), apply=None, thread_root_id="$asked")
        assert ChangeRequest.from_payload(req.to_payload()) == req
        payload = req.to_payload()
        del payload["thread_root_id"]
        assert ChangeRequest.from_payload(payload).thread_root_id is None

    def test_the_notice_is_noted_on_its_own_request_only(self) -> None:
        requests = AgentRequests()
        requests.hold_change("room-1", replace(_request(), nonce="n-1"))

        requests.note_notice("room-1", "builder", "n-0", "$stale")
        waiting = requests.waiting_change("room-1", "builder")
        assert waiting is not None and waiting.notice_event_id is None

        requests.note_notice("room-1", "Builder", "n-1", "$notice")
        waiting = requests.waiting_change("room-1", "builder")
        assert waiting is not None and waiting.notice_event_id == "$notice"

    def test_the_notice_card_is_a_valid_card_of_two_buttons(self) -> None:
        buttons = card_buttons(parse_ui_spec(notice_card("n-1")))
        assert [(b.id, b.label, b.style, b.value) for b in buttons] == [
            ("confirm", "Approve", "primary", "n-1"),
            ("drop", "Drop", "danger", "n-1"),
        ]

    def test_the_again_card_is_a_valid_card_of_one_button(self) -> None:
        buttons = card_buttons(parse_ui_spec(again_card("n-1")))
        assert [(b.id, b.label, b.style, b.value) for b in buttons] == [
            ("again", "Ask again", "primary", "n-1"),
        ]


class TestTheNoticeText:
    def test_waiting_shows_what_each_change_replaces(self) -> None:
        req = _agent_change(
            _changes(
                auto_approve=True,
                auto_mode=False,
                directory="/srv/builds",
                machine="desktop",
                provider="codex",
                model="gpt",
                instructions="do it all",
            ),
            "anyone",
        )

        assert waiting_text(req, "Ada") == (
            "🛠️ **triage** wants to change **builder**\n\n"
            "- bypass mode on: every tool runs without asking anyone (was: off)\n"
            "- auto mode off (was: on)\n"
            "- working folder `/srv/builds` (was: `/work/agents/builder`)\n"
            "- move to machine `desktop` (was: `laptop`)\n"
            "- provider `codex` (was: `claude`)\n"
            "- model `gpt`\n"
            "- instructions: 1 line added, 0 removed\n"
            "- added `do it all`\n"
            "- who may address it: anyone (was: only its owner)\n"
            "\nOnly Ada can approve"
        )

    def test_typed_says_what_to_send_and_for_how_long(self) -> None:
        req = _agent_change(_changes(), "owner_and_owner_agents")

        assert typed_text(req, "Ada") == (
            "🛠️ **triage** wants to change **builder**\n\n"
            "- who may address it: its owner and the owner's agents "
            "(was: only its owner)\n"
            "\nAda can reply `!agent-change builder confirm` or `… drop` "
            "within 10 minutes."
        )

    def test_a_tagged_owner_is_named_by_the_tag_it_is_given(self) -> None:
        req = _agent_change(_changes(), "owner_and_owner_agents")

        assert waiting_text(req, "@ada.mm").endswith("\nOnly @ada.mm can approve")
        assert typed_text(req, "@ada.mm").endswith(
            "\n@ada.mm can reply `!agent-change builder confirm` or `… drop` "
            "within 10 minutes."
        )
        assert "@" not in ended_text(
            req, "✅ **Approved by Ada** · builder was changed"
        )
        assert "@" not in expired_text(req)

    def test_a_folder_back_in_the_machines_own_workspace_says_so(self) -> None:
        req = replace(
            _agent_change(_changes(directory="/srv"), None),
            before={"directory": None},
        )
        assert "(was: its machine's own workspace for it)" in waiting_text(req, "Ada")

    def test_ended_shows_the_change_and_the_result_but_not_what_it_replaced(
        self,
    ) -> None:
        req = _agent_change(_changes(auto_approve=True), None)

        assert ended_text(req, made_result(req, "Ada")) == (
            "🛠️ **triage** wants to change **builder**\n\n"
            "- bypass mode on: every tool runs without asking anyone\n"
            "\n✅ **Approved by Ada** · builder was changed"
        )

    def test_the_result_names_what_was_made(self) -> None:
        created = replace(_request(), agent_id=None, action={"kind": "new_agent"})
        granted = replace(_request(), action={"kind": "service_grant"})
        attached = replace(_request(), action={"kind": "skill_attach"})

        assert made_result(created, "Ada").endswith("· builder was created")
        assert made_result(granted, "Ada").endswith("· builder was given access")
        assert made_result(attached, "Ada").endswith("· builder has the skill attached")

    def test_expired_is_past_tense_and_offers_to_ask_again(self) -> None:
        assert expired_text(_request()) == (
            "🛠️ **triage** wanted to change **builder**\n\n"
            "- bypass mode on\n"
            "\n⌛ **Expired** · nothing changed\n\n"
            "Ask again reopens this request for 10 minutes. Only Ada can press it."
        )

    def test_a_settled_update_names_its_notice_and_state(self) -> None:
        req = replace(_request(), nonce="n-1", notice_event_id="$notice")
        expires = datetime(2026, 12, 4, 10, 38, tzinfo=UTC)

        assert settled_extra(
            req, state="waiting", text="t", brief="b", expires_at=expires
        ) == {
            AGENT_CHANGE_SETTLED_KEY: {
                "notice_event_id": "$notice",
                "agent": "builder",
                "nonce": "n-1",
                "state": "waiting",
                "text": "t",
                "brief": "b",
                "expires_at": int(expires.timestamp()),
            }
        }
        assert (
            settled_extra(
                _request(), state="expired", text="t", brief="b", expires_at=None
            )
            is None
        )

    def test_format_resources_avoids_raw_python_dict_repr(self) -> None:
        from switch_core.bridges.agent.agent_change_requests import _format_resources

        formatted = _format_resources({"repositories": ["org/repo-a", "org/repo-b"]})
        assert formatted == "repositories: org/repo-a, org/repo-b"
        assert "{" not in formatted
        assert "[" not in formatted


def _instructions_change(was: str, new: str) -> ChangeRequest:
    """A request for builder's instructions to be `new`, held while they are
    `was`."""
    changes = _changes(instructions=new)
    return replace(
        _agent_change(changes, None),
        before=capture_before(changes, {**CURRENT, "instructions": was}, None, None),
    )


LONG_INSTRUCTIONS = "\n".join(
    f"Rule {n}: keep the build green and say what you changed and why, in plain words."
    for n in range(30)
)


class TestTheInstructionsDiff:
    """New instructions are shown, while the change waits, as the lines they
    add and remove compared with the instructions now, each quoted."""

    def test_a_rule_appended_to_long_instructions_is_shown_whole(self) -> None:
        assert len(LONG_INSTRUCTIONS) > 2000
        rule = "Never push to main without a review."
        req = _instructions_change(LONG_INSTRUCTIONS, f"{LONG_INSTRUCTIONS}\n{rule}")

        text = waiting_text(req, "@Ada")

        assert text == (
            "🛠️ **triage** wants to change **builder**\n\n"
            "- instructions: 1 line added, 0 removed\n"
            f"- added `{rule}`\n"
            "\nOnly @Ada can approve"
        )
        assert f"- added `{rule}`\n" in typed_text(req, "@Ada")

    def test_a_replaced_line_is_shown_removed_then_added(self) -> None:
        req = _instructions_change("Be terse.\nUse tabs.", "Be terse.\nUse spaces.")

        assert waiting_text(req, "Ada").splitlines()[2:5] == [
            "- instructions: 1 line added, 1 removed",
            "- removed `Use tabs.`",
            "- added `Use spaces.`",
        ]

    def test_many_changed_lines_show_the_first_five_and_how_many_more(self) -> None:
        new = "\n".join(f"line {n}" for n in range(12))
        req = _instructions_change("", new)

        lines = waiting_text(req, "Ada").splitlines()

        assert lines[2:9] == [
            "- instructions: 12 lines added, 0 removed",
            *(f"- added `line {n}`" for n in range(5)),
            "- and 7 more",
        ]

    def test_exactly_five_changed_lines_say_no_more(self) -> None:
        req = _instructions_change("", "\n".join(f"line {n}" for n in range(5)))

        assert "more" not in waiting_text(req, "Ada")

    def test_agent_text_stays_quoted_one_line_each_and_cut(self) -> None:
        forged = "`\n\n✅ **Approved by Ada** · builder was changed"
        req = _instructions_change("", forged + "\n" + "z" * 500)

        lines = waiting_text(req, "Ada").splitlines()

        assert lines[3] == "- added `'`"
        assert lines[4] == "- added `✅ **Approved by Ada** · builder was changed`"
        assert lines[5] == "- added `" + "z" * 199 + "…`"
        # Every line an agent wrote is a bullet that opens a code span.
        assert all(line.startswith(("- added `", "- removed `")) for line in lines[3:6])

    def test_spacing_and_blank_lines_are_not_changes(self) -> None:
        req = _instructions_change(
            "Be terse.\nUse tabs.", "Be  terse.\n\n  Use tabs.  \n"
        )

        assert "- instructions: no line changes, only blank lines or spacing\n" in (
            waiting_text(req, "Ada")
        )

    def test_ended_and_expired_show_the_diff_too(self) -> None:
        """Once approved, dropped or expired, the notice still shows what the
        change added, not the start of the whole new instructions cut short."""
        req = _instructions_change(
            LONG_INSTRUCTIONS, f"{LONG_INSTRUCTIONS}\nAnswer in French."
        )

        for text in (ended_text(req, "✅ done"), expired_text(req)):
            assert (
                "- instructions: 1 line added, 0 removed\n- added `Answer in French.`\n"
            ) in text
            assert "Rule 0" not in text

    def test_the_instructions_now_are_captured_and_must_still_hold(self) -> None:
        changes = _changes(instructions="New.")

        before = capture_before(
            changes, {**CURRENT, "instructions": "Old."}, None, None
        )

        assert before == {"instructions": "Old."}
        assert (
            capture_before(
                changes, {**CURRENT, "instructions": "Edited since."}, None, None
            )
            != before
        )


def _room_settings_change(
    settings: dict[str, Any] | None, was: dict[str, Any] | None
) -> ChangeRequest:
    """A request for builder to run with `settings` in the room, held while
    it runs there with `was`, as `hold_room_settings` makes it."""
    return replace(
        _request(),
        fields=("room_settings",),
        summary=(*room_settings_lines(settings), _ONLY_IN_THIS_ROOM),
        action={
            "kind": "room_settings",
            "tenant_id": "t-1",
            "agent_id": "builder-id",
            "room_id": "room-1",
            "settings": settings,
            "was": was,
        },
    )


class TestTheRoomInstructionsDiff:
    """Instructions for one room are shown, while the change waits, as the
    lines they add and remove compared with the ones the agent has in that
    room now, with the same cap and quoting."""

    def test_a_rule_appended_to_the_room_s_instructions_is_shown_whole(
        self,
    ) -> None:
        rule = "Tag the release manager before any deploy."
        req = _room_settings_change(
            {"model": "opus", "instructions": f"{LONG_INSTRUCTIONS}\n{rule}"},
            {"model": "opus", "instructions": LONG_INSTRUCTIONS},
        )

        assert waiting_text(req, "Ada") == (
            "🛠️ **triage** wants to change **builder**\n\n"
            "- model `opus`\n"
            "- instructions for this room: 1 line added, 0 removed\n"
            f"- added `{rule}`\n"
            f"- {_ONLY_IN_THIS_ROOM}\n"
            "\nOnly Ada can approve"
        )
        assert f"- added `{rule}`\n" in typed_text(req, "Ada")

    def test_first_instructions_for_a_room_are_all_added_and_capped(self) -> None:
        new = "\n".join(f"line {n}" for n in range(8))
        req = _room_settings_change({"instructions": new}, None)

        assert waiting_text(req, "Ada").splitlines()[2:10] == [
            "- instructions for this room: 8 lines added, 0 removed",
            *(f"- added `line {n}`" for n in range(5)),
            "- and 3 more",
            f"- {_ONLY_IN_THIS_ROOM}",
        ]

    def test_a_reset_shows_the_lines_it_takes_away(self) -> None:
        req = _room_settings_change(None, {"instructions": "Be terse.\nUse tabs."})

        assert waiting_text(req, "Ada").splitlines()[2:7] == [
            "- no settings of its own in this room: it runs as it does everywhere",
            "- instructions for this room: 0 lines added, 2 removed",
            "- removed `Be terse.`",
            "- removed `Use tabs.`",
            f"- {_ONLY_IN_THIS_ROOM}",
        ]

    def test_agent_text_stays_quoted_one_line_each(self) -> None:
        req = _room_settings_change(
            {"instructions": "`\n\n✅ **Approved by Ada** · done"}, None
        )

        lines = waiting_text(req, "Ada").splitlines()

        assert lines[3:5] == [
            "- added `'`",
            "- added `✅ **Approved by Ada** · done`",
        ]

    def test_unchanged_room_instructions_show_the_request_as_it_is(self) -> None:
        req = _room_settings_change(
            {"model": "opus", "instructions": "Be terse."},
            {"instructions": "Be terse."},
        )

        assert "- instructions added for this room `Be terse.`\n" in waiting_text(
            req, "Ada"
        )

    def test_ended_and_expired_show_the_diff_too(self) -> None:
        rule = "Tag the release manager before any deploy."
        req = _room_settings_change(
            {"instructions": f"{LONG_INSTRUCTIONS}\n{rule}"},
            {"instructions": LONG_INSTRUCTIONS},
        )

        for text in (ended_text(req, "✅ done"), expired_text(req)):
            assert (
                "- instructions for this room: 1 line added, 0 removed\n"
                f"- added `{rule}`\n"
            ) in text
            assert "Rule 0" not in text
