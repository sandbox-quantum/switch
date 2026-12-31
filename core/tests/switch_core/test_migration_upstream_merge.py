"""The rebase onto upstream: one migration head, and the test server's way up.

Hosted agents v2's migrations started from upstream's `c7715ebb95c9`, and
upstream added 12 of its own from the same point. `4e634b519462` merges the two
heads, and `f3b937246dcd` joins that merge with main's later head (`10f6d02ac5bc`).
`31ab60609360` then joins `f3b937246dcd` with main's next head (`689d7d8ff913`),
after main's ten revisions from `10f6d02ac5bc`; a database at `f3b937246dcd`
(the test server since 9 Nov) upgrades through exactly those ten, that merge,
main's `95b5d17f4519` and the head. The head, `9b1630d39363`, joins
`31ab60609360` with main's `95b5d17f4519`, so a database at `31ab60609360`
upgrades through exactly `95b5d17f4519` and `9b1630d39363`. The head,
`31f9c357ce29`, joins `9b1630d39363` with main's six revisions to
`c8e2f4a6b1d3`, and sets the `cloud_machines.stop_reason` check to both
chains' values (main's `admin`, v2's `paused` and `turned_off`). That was
the fourth merge; the fifth, `abc98bfaa469`, joins it with main's three
revisions to `861ff8767cf4`, so a database at `31f9c357ce29` upgrades through
exactly those three and that merge. The head, `7578dcab9d39`, joins the fifth
merge with main's `c8e4a1f7d392`; the head, `0c3b39b59766`, joins that sixth
merge with main's `b7e2c4a9d1f6`; the head, `97c1c62e3ca3`, joins that seventh
merge with main's `c5d1e8f3a6b2`; the ninth, `651ee78b6cbc`, joins that eighth
merge with main's five revisions to `e2c7a94f1b38`; the tenth, `efd7dfbd0bb7`,
joins that ninth merge with main's seven revisions to `e5b2c8d4f1a7`; the
eleventh, `850587725db3`, joins that tenth merge with main's `f3a9c1d7e2b4`; the
twelfth, `d9e4b7a2c615`, joins the eleventh with main's three revisions to
`c18f5ebeef66`. Our hosted migrations (`c118ea00053c` to `b3e9a4c71d52`)
follow the twelfth merge, and the thirteenth, `f7c2a5e9d304`, joins them with
main's `e223eae63078`; it is the head.
The test server's database is stamped `a90e3df4fe3f`, inside our chain,
so its next upgrade must run our remaining revision (`e11b7c3d9a2f`) and all 12
of upstream's, then the merge. This builds a database of its own (never the
shared test schema) and checks: one head; a fresh database upgrades to it; and
a database stopped at `a90e3df4fe3f` then upgrades to head, ending with one
object from each upstream revision that makes one, plus our `revoked_by`; and
rows already there at `a90e3df4fe3f` come through upstream's two revisions that
act on existing data.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from switch_core.db.schema_version import record_expand_only
from tests.migration_templates import database_at

_CORE = Path(__file__).resolve().parents[2]
_MIGRATION_DB = "migration_upstream_merge"
_ELEVENTH_MERGE = "850587725db3"
# The twelfth merge, joining the eleventh with main's three revisions to
# `c18f5ebeef66` (frozen rooms, suspensions, decision backends).
_TWELFTH_MERGE = "d9e4b7a2c615"
_MAIN_TWELFTH = ("a3f9c1e7d205", "a3f9c2d71e08", "c18f5ebeef66")
_ELEVENTH_MAIN_HEAD = "f3a9c1d7e2b4"
_NINTH_MERGE = "651ee78b6cbc"
_TENTH_MAIN_HEAD = "e5b2c8d4f1a7"
_TENTH_MERGE = "efd7dfbd0bb7"
# Our revisions after the twelfth merge, in order.
_AFTER_MERGE = (
    "c118ea00053c",  # hosted migrations
    "e5c1a8f3b294",  # a box stopped because its owner is suspended
    "b3e9a4c71d52",  # the warm pool tables
)
# Main's one revision after `c18f5ebeef66` (drop server connectors), and the
# thirteenth merge, joining it with ours: the head.
_MAIN_THIRTEENTH = "e223eae63078"
_THIRTEENTH_MERGE = "f7c2a5e9d304"
# Ours after the thirteenth merge, in order; the last is the head.
_AFTER_THIRTEENTH = ("85dfde4a8300",)  # the box operator's live boxes and ceiling
# Main's three revisions after `e223eae63078` (the audit purge function,
# `expedite_deletion`, process leases' `booting`), and the fourteenth merge
# joining them with ours.
_MAIN_FOURTEENTH = ("f2c8a4d17e93", "a9d3e6f1c2b7", "a25845a0e7be")
_FOURTEENTH_MERGE = "4899866041ab"
# Main's one revision after `a25845a0e7be` (the team survey and license
# columns), and the fifteenth merge joining it with ours.
_MAIN_FIFTEENTH = "df57881f482a"
_FIFTEENTH_MERGE = "5c50c7ae76dd"
# Ours after the fifteenth merge, in order.
_AFTER_FIFTEENTH = (
    "b7e4a2c9d1f3",  # a migration retry's attempt and box generation
    "c7e1a4b9d2f3",  # a box's claimed_at, for the onboarding grace
)
# Main's one revision after the fifteenth merge, and the sixteenth merge
# joining it with ours.
_MAIN_SIXTEENTH = "8e3f1a6c2d94"  # users.organizations_created
_SIXTEENTH_MERGE = "e4b9d1c7a2f5"
# Ours after the sixteenth merge, in order.
_AFTER_SIXTEENTH = (
    "a7d3e9f1c4b2",  # users.hosted_deleting_at
    "3f7ef60b3c12",  # rooms.metadata routing, decision_settings.default_routing
    "b3e7d1a9c4f2",  # server_settings
    "7b4d2e9c1a30",  # pending_decisions: posts of files
    "5f2c8e1a9d47",  # decision_settings: no model choice
    "c4e1a7d93b52",  # identity sessions
    "a1d7c3e9f402",  # users.created_directory_organization_id
    "6ad4b2e3b0ea",  # lookups for the sweeps with work due
    "6bd198b5da88",  # external_users by member client
    "fe9cf47d119d",  # the session-activity writer announces
    "5a3eb69967ad",  # the orphaned-file sweep's index
    "f2c8d4a6b1e3",  # cloud_machines.tenant_id: a box per person per workspace
    "c3e8a1f5d2b7",  # box_update_records
    "a6d3f1c8e925",  # an operation's progress and input
    "803c5299c92e",  # turn_status_posts.removed_at
    "c8d9e0f1a2b3",  # claim agent_first_reply for existing agents
    "b6d2e9f4a1c7",  # deployment_identity.pseudonym_key
)
# The support requests revision, which follows `_SUPPORT_REQUESTS_PARENT`
# beside the last of ours after the sixteenth merge, and the seventeenth merge
# joining the two.
_SUPPORT_REQUESTS_PARENT = "c8d9e0f1a2b3"
_SUPPORT_REQUESTS = "f3a8c1d5e7b9"
_SEVENTEENTH_MERGE = "a9c4e2f7b1d3"
# Ours after the seventeenth merge, in order; the last is the head.
_AFTER_SEVENTEENTH = (
    "a6f3c2d91e07",  # room schedules' skipped runs
    "b8e4d1c7a259",  # a room's run of agents naming agents
    "d4f8b2a6c913",  # agent_controllers.features
    "d2f7a3c9e5b1",  # users.email_verified_at
    "d4a8f2c6e1b7",  # channel_connection_notices
    "e7a2c9f4b816",  # hosted_operator_reports.rollout
    "f4b9c2e8a3d1",  # pending_agent_requests
    "b1cd35fd8d20",  # channel_connection_notices.predates_notice
    "b8d3f1a6c2e4",  # pending_agent_requests.lapsed_at and its lookup
    "038de743f2c5",  # tenants_with_login_checks_to_sweep
    "c35549201790",  # tenants.services_on_by_default on
    "182e110d454d",  # users.free_beta_seen_at
    "a7d3e91c4b62",  # invitations.organization_link and allowed_domains
    "b4e8c2d7f915",  # service_grants.chosen_resources and reach_checked_at
    "e6b3d9a2c418",  # box_update_records idle stops, rollout_target_since
    "c7d2e9a4f816",  # card_answers
    "63672a65f361",  # session-activity posts on platforms that cannot edit
    "9d4e7f12b801",  # skills MVP tables
    "bd4f29bd588b",  # Google products take Google Workspace's settings
    "a9c4e1f7b2d3",  # room_agents.settings
    "b61ac7cab64b",  # agent_events.created_at is when the event was inserted
    "82b2eb7cd84f",  # custom_connectors
    "c3f7e8a1b204",  # purge_expired_organization_audit_history
    "d4e8f9a2c305",  # rooms.bridge_disconnected_at, messages_purge_after
    "e5f9a0b3d406",  # organizations trial lifecycle columns
    "c2e4a8b1d903",  # skills phase 2 PR 1 provenance columns
    "d5f1c3a8e204",  # user_skills.imported_at
    "d9e4f1a2b3c4",  # service_grants.destructive_mode and allowed_destructive_tools
    "8c41e7a2d5f3",  # trust agent inventory
    "eae2e4bde917",  # skills sharing: read_visibility and kept copies
    "b7c3e9d14a62",  # skills sharing: admin switch and removal notices
    "b8d4f2a6c913",  # box_update_requests
    "d4a7c2e9b815",  # agent_secrets, their grants and deliveries
    "f1c8a3d6b402",  # one pending secret request per agent and name
    "a4d8e2f19c3b",  # skill_blobs storage column for optional S3
    "e7a41c9d2b63",  # the index for clearing a deleted client from messages
    "b5d2e8f1c7a4",  # session activity description, tool, tokens and background
    "1700cccdd565",  # plugins and room_items
    "c4a1e7d2b9f3",  # apps
    "a8f3c6d1e2b7",  # plugins absorb apps
    "e3b9d4a7c612",  # plugins: what the relay needs to reach a store
    "0aeb97186e99",  # hosted_operator_reports.rollout_movable_seen_at
    "100f586ab197",  # box_update_records.movable_at
    "5c1e7a9d2b40",  # box update rollout generation
    "8d3f6b2a1c57",  # box_update_targets
    "fd59538d63a9",  # cloud_machines.wake_held_at
    "3b7e1c9a5d24",  # cloud_machines box rollback and no-room retries
    "44f12dc6c6a7",  # collaboration_bridges.adapter_state
    "52f9cd717c8f",  # the index for the turns running in a room
)
_TARGET_ROOM_ID = "c8f1a2b4d903"
_TARGET_ROOM_ID_PARENT = "3b7e1c9a5d24"
_EIGHTEENTH_MERGE = "9a4e7c2f1b86"
_MAIN_NINETEENTH = (
    "c9e2f5a7d314"  # plug-ins hosted by Switch: files, versions, kept stores
)
_NINETEENTH_MERGE = "b3d6f1a8c420"
_AFTER_NINETEENTH = (
    "f6a1b4c7d508",  # session_activity_items context and compactions
)
_AFTER_TWENTY_FIRST = (
    "d7a4c1e86b52",  # how an app is shown: its steps, colour and cover
    "e1b5d2f97a63",  # an app's look kept by the workspace, and its setup
)
_AFTER_TWENTY_SECOND = (
    "6c2a9e4f1b37",  # service_grants.withheld_permissions
)
# Ours on a branch of its own from `52f9cd717c8f` (room_user_skills), the
# merge joining it with main's hosted plug-ins revision, the twentieth merge
# joining that with the nineteenth, the twenty-first, joining that with
# main's revision after the nineteenth, the twenty-second, joining that
# with main's two after it, and the twenty-third, joining that with main's
# one after those. Ours after that merge, the head, shows an agent's tool
# details.
_ROOM_USER_SKILLS = "c4a7e2d9b815"
_ROOM_SKILLS_MERGE = "cf05faad0ccd"
_TWENTIETH_MERGE = "abad68c23610"
_TWENTY_FIRST_MERGE = "923ef0b01066"
_TWENTY_SECOND_MERGE = "be7ac84f0b14"
_TWENTY_THIRD_MERGE = "2ad7638fad12"
_AFTER_TWENTY_THIRD = (
    "b7d2e9f4a1c8",  # the files an item holds, uploads and object deletions
    "e3a9c4b1d7f2",  # source archive on hosted plug-in versions
    "c3f8a1d27e54",  # agents.tool_details
)
_HEAD = _AFTER_TWENTY_THIRD[-1]
_EIGHTH_MAIN_MERGE = "97c1c62e3ca3"
_MAIN_ARCHIVE_HEAD = "e2c7a94f1b38"
_SEVENTH_MAIN_MERGE = "0c3b39b59766"
_EIGHTH_MAIN_HEAD = "c5d1e8f3a6b2"
_SIXTH_MAIN_MERGE = "7578dcab9d39"
_SEVENTH_MAIN_HEAD = "b7e2c4a9d1f6"
_FIFTH_MAIN_MERGE = "abc98bfaa469"
_SIXTH_MAIN_HEAD = "c8e4a1f7d392"
_FOURTH_MAIN_MERGE = "31f9c357ce29"
_FIFTH_MAIN_HEAD = "861ff8767cf4"
_THIRD_MAIN_MERGE = "9b1630d39363"
_FOURTH_MAIN_HEAD = "c8e2f4a6b1d3"
_SECOND_MAIN_MERGE = "31ab60609360"
_THIRD_MAIN_HEAD = "95b5d17f4519"
_FIRST_MAIN_MERGE = "f3b937246dcd"
_SECOND_MAIN_HEAD = "689d7d8ff913"
_UPSTREAM_MERGE = "4e634b519462"
_MAIN_HEAD = "10f6d02ac5bc"
_TEST_SERVER = "a90e3df4fe3f"
_OURS_AFTER_TEST_SERVER = "e11b7c3d9a2f"

# Upstream's 12 revisions between `9db12105a` and `473c2e64b`, each with what it
# leaves behind. A merge or a data-only revision leaves no object of its own, so
# it is checked by being on the path the upgrade ran (`_UPSTREAM` below).
_UPSTREAM = (
    "f68b679599ab",  # workspace services off by default
    "a4c1e7b93d20",  # template installs
    "b7e2f4a91c35",  # cascade room attachments
    "e5a9c3d71f08",  # merge: template installs and attachments
    "d4e8a1c5b7f3",  # console direct chats with people are groups (data only)
    "e2c7b9a4d816",  # chat reads
    "f4a9c2e7b153",  # rooms chat operation unique
    "ddd07a1fcdcb",  # session activity: room in announcements
    "b7e1d4c9a2f6",  # session activity: step in announcements
    "238c68b7306e",  # organizations
    "5c2e8f17a9d4",  # tenants bindable by user
    "9d41b7e2c6a3",  # organization audit events
)

# Main's 8 revisions between `473c2e64b` and `0f7f96732`, which the merge
# head `_HEAD` brings in beside ours. Checked by being on the upgrade's path.
_MAIN = (
    "f2a9c7d41e08",  # announce each message's type
    "bad5099ef32b",  # auth_rows_notify
    "063652bcb450",  # index room_agents on agent_id
    "4103210581d6",  # room_access_notify
    "ad15e53358fe",  # announce after commit
    "3b81c0e5d9a7",  # external user link requests
    "22e1d92cfd4c",  # drop older links to shared accounts
    _MAIN_HEAD,  # organization connector apps
)

# Main's 10 revisions between `0f7f96732` and `807a1f94d`, from `_MAIN_HEAD` to
# `_SECOND_MAIN_HEAD`, which `_SECOND_MAIN_MERGE` joins with `_FIRST_MAIN_MERGE`.
# `_HEAD` then joins `_SECOND_MAIN_MERGE` with main's next, `_THIRD_MAIN_HEAD`.
_MAIN_AGAIN = (
    "f2b8d6c1a4e9",  # directory organizations of a user
    "a7c3e9f15b20",  # directory mirror
    "c3d9a1f7b246",  # tenants of organization
    "a3c5e7f9b1d2",  # merge owner into admin
    "a3d9f6c2b871",  # audit events outlive their tenant
    "d8a4e2c61f07",  # data retention
    "e5c1b7a93d28",  # person erasures
    "c7b2e9f4a1d6",  # session version
    "f3a8d1c6b927",  # api key expiry
    _SECOND_MAIN_HEAD,  # decision settings and pending decisions
)

# Main's 6 revisions after `_THIRD_MAIN_HEAD`, which `_HEAD` joins with
# `_THIRD_MAIN_MERGE`. One line, so they run in this order.
_MAIN_FOURTH = (
    "c7e2a9d41b63",  # room schedules
    "ab802e19c401",  # session activity: subagent progress
    "a4c7e2d9b813",  # card answers
    "e3b8d1f6a2c4",  # an administrator's stop of a cloud machine
    "7105e0bea527",  # organization audit events outlive their organization
    _FOURTH_MAIN_HEAD,  # documents a room template made
)

# Main's 3 revisions after `_FOURTH_MAIN_HEAD`, which `_HEAD` joins with
# `_FOURTH_MAIN_MERGE`. One line, so they run in this order.
_MAIN_FIFTH = (
    "d41f9a7c2e58",  # template run records
    "d3a8f1c62b07",  # hidden official templates
    _FIFTH_MAIN_HEAD,  # when telemetry was switched on, and first ready
)

# Main's 5 revisions after `_EIGHTH_MAIN_HEAD`, which `_HEAD` joins with
# `_EIGHTH_MAIN_MERGE`. One line, so they run in this order.
_MAIN_NINTH = (
    "947ed1a48729",  # service connection choices and method
    "c3f8a2e61d94",  # room admins
    "d7a3c1e9f205",  # mid-turn steering
    "b7d24e9c1f53",  # organization Switch Trust settings
    _MAIN_ARCHIVE_HEAD,  # archived workspaces
)

# Main's 7 revisions after `_MAIN_ARCHIVE_HEAD`, which `_TENTH_MERGE` joins with
# `_NINTH_MERGE`. One line, so they run in this order.
_MAIN_TENTH = (
    "a3f61c9d2e47",  # auth attempts and revoked sessions
    "368b45a3d82d",  # browser handoffs
    "c4a1f7e2d9b6",  # bridge message map: further posts
    "c51c99c9452a",  # browser handoffs and further posts, one line again
    "c8ceb570bbad",  # templates' use case
    "8e1c5e9b7d77",  # who ran a template run
    _TENTH_MAIN_HEAD,  # retire the bundled Mattermost bridge
)

# Every value the head's `ck_cloud_machine_stop_reason` allows.
_STOP_REASONS = (
    "idle",
    "owner",
    "paused",
    "turned_off",
    "admin",
    "migration",
    "suspended",
)

# (revision, what to look for, SQL returning 1 when it is there)
_OBJECTS = (
    (
        "f68b679599ab",
        "tenants.services_on_by_default",
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'tenants' AND column_name = 'services_on_by_default'",
    ),
    (
        "a4c1e7b93d20",
        "table template_installs",
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'template_installs'",
    ),
    (
        "b7e2f4a91c35",
        "fk_room_agents_room ON DELETE CASCADE",
        "SELECT count(*) FROM pg_constraint "
        "WHERE conname = 'fk_room_agents_room' AND confdeltype = 'c'",
    ),
    (
        "e2c7b9a4d816",
        "table chat_reads",
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'chat_reads'",
    ),
    (
        "f4a9c2e7b153",
        "index uq_rooms_chat_operation_id",
        "SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_rooms_chat_operation_id'",
    ),
    (
        "ddd07a1fcdcb",
        "switch_notify_session_activity() names room_id",
        "SELECT count(*) FROM pg_proc WHERE proname = 'switch_notify_session_activity' "
        "AND prosrc LIKE '%''room_id''%'",
    ),
    (
        "b7e1d4c9a2f6",
        "switch_notify_session_activity() names item_id",
        "SELECT count(*) FROM pg_proc WHERE proname = 'switch_notify_session_activity' "
        "AND prosrc LIKE '%''item_id''%'",
    ),
    (
        "238c68b7306e",
        "table organizations",
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'organizations'",
    ),
    (
        "5c2e8f17a9d4",
        "function tenants_bindable_by_user",
        "SELECT count(*) FROM pg_proc WHERE proname = 'tenants_bindable_by_user'",
    ),
    (
        "9d41b7e2c6a3",
        "table organization_audit_events",
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_name = 'organization_audit_events'",
    ),
    (
        _OURS_AFTER_TEST_SERVER,
        "agent_controllers.revoked_by",
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'agent_controllers' AND column_name = 'revoked_by'",
    ),
    (
        _THIRD_MAIN_HEAD,
        "index ix_tenant_members_user_id",
        "SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_tenant_members_user_id'",
    ),
    (
        "ab802e19c401",
        "session_activity_items.subagent",
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'session_activity_items' AND column_name = 'subagent'",
    ),
    (
        _FOURTH_MAIN_HEAD,
        "documents.from_template",
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'documents' AND column_name = 'from_template'",
    ),
    (
        _ELEVENTH_MAIN_HEAD,
        "agent_controllers.device_hash",
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'agent_controllers' AND column_name = 'device_hash'",
    ),
)


def _script() -> ScriptDirectory:
    config = Config(str(_CORE / "alembic.ini"))
    config.set_main_option("script_location", str(_CORE / "switch_core" / "migrations"))
    return ScriptDirectory.from_config(config)


def _upgrade(revision: str, ran: list[str] | None = None) -> Any:
    """Upgrade to `revision`, recording each revision applied in `ran`."""

    def move(connection: Connection) -> None:
        config = Config(str(_CORE / "alembic.ini"))
        script = _script()

        def step(current: Any, context: Any) -> Any:
            steps = script._upgrade_revs(revision, current)
            if ran is not None:
                ran.extend(s.revision.revision for s in steps)
            return steps

        with EnvironmentContext(config, script, fn=step) as environment:
            # As `migrations/env.py` runs it, so a revision the hook can't
            # record fails here too.
            environment.configure(
                connection=connection, on_version_apply=[record_expand_only]
            )
            with environment.begin_transaction():
                environment.run_migrations()

    return move


def _without_main_thirteenth(ran: list[str]) -> list[str]:
    """An upgrade from before the thirteenth merge ends with that merge, and
    runs main's `e223eae63078` once, somewhere after its parent `c18f5ebeef66`
    (when that runs too). Check that, and return the run without the two."""
    # Ours after the twenty-third merge last; then the twenty-third merge; then the
    # twenty-second merge, with main's two after the nineteenth's
    # line once each, in order, after their parent; then the twenty-first
    # last; the twentieth once, after the nineteenth; our room_user_skills
    # merge once, after both its parents; room_user_skills once, after its
    # parent.
    assert tuple(ran[-len(_AFTER_TWENTY_THIRD) :]) == _AFTER_TWENTY_THIRD
    ran = ran[: -len(_AFTER_TWENTY_THIRD)]
    assert ran[-1] == _TWENTY_THIRD_MERGE
    ran = ran[:-1]
    after = (*_AFTER_NINETEENTH, *_AFTER_TWENTY_FIRST, *_AFTER_TWENTY_SECOND)
    at = [ran.index(r) for r in after]
    assert at == sorted(at)
    assert ran.index(_TWENTY_SECOND_MERGE) > ran.index(_AFTER_TWENTY_FIRST[-1])
    assert all(ran.count(r) == 1 for r in (*_AFTER_TWENTY_FIRST, *_AFTER_TWENTY_SECOND))
    ran = [r for r in ran if r not in _AFTER_TWENTY_SECOND]
    assert ran[-1] == _TWENTY_SECOND_MERGE
    ran = ran[:-1]
    ran = [r for r in ran if r not in _AFTER_TWENTY_FIRST]
    assert ran[-1] == _TWENTY_FIRST_MERGE
    ran = ran[:-1]
    assert ran.count(_TWENTIETH_MERGE) == 1
    assert ran.index(_TWENTIETH_MERGE) > ran.index(_NINETEENTH_MERGE)
    ran = [r for r in ran if r != _TWENTIETH_MERGE]
    assert ran.count(_ROOM_SKILLS_MERGE) == 1
    assert ran.index(_ROOM_SKILLS_MERGE) > ran.index(_MAIN_NINETEENTH)
    ran = [r for r in ran if r != _ROOM_SKILLS_MERGE]
    assert ran.count(_ROOM_USER_SKILLS) == 1
    if "52f9cd717c8f" in ran:
        assert ran.index(_ROOM_USER_SKILLS) > ran.index("52f9cd717c8f")
    ran = [r for r in ran if r != _ROOM_USER_SKILLS]
    # Ours after the nineteenth merge last, then that merge, with main's hosted-plugins revision once after
    # 52f9cd717c8f, then eighteenth merge, with target_room_id once after its
    # parent, then ours after the seventeenth merge in order.
    assert ran[-len(_AFTER_NINETEENTH) :] == list(_AFTER_NINETEENTH)
    ran = ran[: -len(_AFTER_NINETEENTH)]
    assert ran[-1] == _NINETEENTH_MERGE
    ran = ran[:-1]
    assert ran.count(_MAIN_NINETEENTH) == 1
    if _AFTER_SEVENTEENTH[-1] in ran:
        assert ran.index(_MAIN_NINETEENTH) > ran.index(_AFTER_SEVENTEENTH[-1])
    ran = [r for r in ran if r != _MAIN_NINETEENTH]
    assert ran[-1] == _EIGHTEENTH_MERGE
    ran = ran[:-1]
    assert ran.count(_TARGET_ROOM_ID) == 1
    if _TARGET_ROOM_ID_PARENT in ran:
        assert ran.index(_TARGET_ROOM_ID) > ran.index(_TARGET_ROOM_ID_PARENT)
    ran = [r for r in ran if r != _TARGET_ROOM_ID]
    assert ran[-len(_AFTER_SEVENTEENTH) :] == list(_AFTER_SEVENTEENTH)
    ran = ran[: -len(_AFTER_SEVENTEENTH)]
    assert ran[-1] == _SEVENTEENTH_MERGE
    ran = ran[:-1]
    assert ran.count(_SUPPORT_REQUESTS) == 1
    if _SUPPORT_REQUESTS_PARENT in ran:
        assert ran.index(_SUPPORT_REQUESTS) > ran.index(_SUPPORT_REQUESTS_PARENT)
    ran = [r for r in ran if r != _SUPPORT_REQUESTS]
    # Ours after the sixteenth merge last of the rest, in order.
    assert ran[-len(_AFTER_SIXTEENTH) :] == list(_AFTER_SIXTEENTH)
    ran = ran[: -len(_AFTER_SIXTEENTH)]
    # The sixteenth merge last of the rest, and main's one after the fifteenth
    # merge once, somewhere after that merge.
    assert ran[-1] == _SIXTEENTH_MERGE
    ran = ran[:-1]
    assert ran.count(_MAIN_SIXTEENTH) == 1
    if _FIFTEENTH_MERGE in ran:
        assert ran.index(_MAIN_SIXTEENTH) > ran.index(_FIFTEENTH_MERGE)
    ran = [r for r in ran if r != _MAIN_SIXTEENTH]
    # Ours after the fifteenth merge last of the rest, in order.
    assert ran[-len(_AFTER_FIFTEENTH) :] == list(_AFTER_FIFTEENTH)
    ran = ran[: -len(_AFTER_FIFTEENTH)]
    # The fifteenth merge last of the rest, and main's one after
    # `a25845a0e7be` once, somewhere after that parent.
    assert ran[-1] == _FIFTEENTH_MERGE
    ran = ran[:-1]
    assert ran.count(_MAIN_FIFTEENTH) == 1
    assert ran.index(_MAIN_FIFTEENTH) > ran.index(_MAIN_FOURTEENTH[-1])
    ran = [r for r in ran if r != _MAIN_FIFTEENTH]
    # The fourteenth merge last of the rest, and main's three after the
    # thirteenth (in their order, after their parent `e223eae63078`), then as
    # before.
    assert ran[-1] == _FOURTEENTH_MERGE
    ran = ran[:-1]
    assert [r for r in ran if r in _MAIN_FOURTEENTH] == list(_MAIN_FOURTEENTH)
    if _MAIN_THIRTEENTH in ran:
        assert ran.index(_MAIN_FOURTEENTH[0]) > ran.index(_MAIN_THIRTEENTH)
    ran = [r for r in ran if r not in _MAIN_FOURTEENTH]
    tail = len(_AFTER_THIRTEENTH)
    assert ran[-tail:] == list(_AFTER_THIRTEENTH)
    assert ran[-tail - 1] == _THIRTEENTH_MERGE
    body = ran[: -tail - 1]
    assert body.count(_MAIN_THIRTEENTH) == 1
    if _MAIN_TWELFTH[-1] in body:
        assert body.index(_MAIN_THIRTEENTH) > body.index(_MAIN_TWELFTH[-1])
    return [r for r in body if r != _MAIN_THIRTEENTH]


async def _engine(postgres_url: str, revision: str) -> AsyncEngine:
    """An engine on this module's database, already at `revision`, as
    `_upgrade` would have left it."""
    return create_async_engine(
        await database_at(postgres_url, _MIGRATION_DB, revision, (record_expand_only,))
    )


async def _empty_engine(postgres_url: str) -> AsyncEngine:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{_MIGRATION_DB}"'))
        await connection.execute(text(f'CREATE DATABASE "{_MIGRATION_DB}"'))
    await admin.dispose()
    base, _, _ = postgres_url.rpartition("/")
    return create_async_engine(f"{base}/{_MIGRATION_DB}")


async def _drop(postgres_url: str) -> None:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'DROP DATABASE IF EXISTS "{_MIGRATION_DB}"'))
    await admin.dispose()


async def _version(engine: AsyncEngine) -> list[str]:
    async with engine.begin() as connection:
        rows = await connection.execute(text("SELECT version_num FROM alembic_version"))
        return sorted(row[0] for row in rows)


async def _missing(engine: AsyncEngine) -> list[str]:
    """The objects from `_OBJECTS` that aren't in the database."""
    missing = []
    async with engine.begin() as connection:
        for revision, what, query in _OBJECTS:
            if (await connection.execute(text(query))).scalar_one() != 1:
                missing.append(f"{revision}: {what}")
    return missing


def test_there_is_exactly_one_head_and_it_is_the_merge() -> None:
    """One head, ours after the sixteenth merge, which joins a straight line of ours after
    the fifteenth merge with main's one revision after it; the fifteenth joins
    the fourteenth with main's next;
    the fourteenth joins ours after the thirteenth merge with main's three
    after its own; the thirteenth joins our hosted migrations (after the
    twelfth merge, which joins the eleventh with main's three) with main's
    next."""
    script = _script()
    assert script.get_heads() == [_HEAD]
    for revision, parent in zip(
        _AFTER_TWENTY_THIRD, (_TWENTY_THIRD_MERGE, *_AFTER_TWENTY_THIRD), strict=False
    ):
        after = script.get_revision(revision)
        assert after is not None
        assert set(after._all_down_revisions) == {parent}
    twenty_third = script.get_revision(_TWENTY_THIRD_MERGE)
    assert twenty_third is not None
    assert set(twenty_third._all_down_revisions) == {
        _AFTER_TWENTY_SECOND[-1],
        _TWENTY_SECOND_MERGE,
    }
    twenty_second = script.get_revision(_TWENTY_SECOND_MERGE)
    assert twenty_second is not None
    assert set(twenty_second._all_down_revisions) == {
        _AFTER_TWENTY_FIRST[-1],
        _TWENTY_FIRST_MERGE,
    }
    twenty_first = script.get_revision(_TWENTY_FIRST_MERGE)
    assert twenty_first is not None
    assert set(twenty_first._all_down_revisions) == {
        _AFTER_NINETEENTH[-1],
        _TWENTIETH_MERGE,
    }
    twentieth = script.get_revision(_TWENTIETH_MERGE)
    assert twentieth is not None
    assert set(twentieth._all_down_revisions) == {
        _NINETEENTH_MERGE,
        _ROOM_SKILLS_MERGE,
    }
    room_skills_merge = script.get_revision(_ROOM_SKILLS_MERGE)
    assert room_skills_merge is not None
    assert set(room_skills_merge._all_down_revisions) == {
        _ROOM_USER_SKILLS,
        _MAIN_NINETEENTH,
    }
    assert (
        script.get_revision(_ROOM_USER_SKILLS).down_revision  # type: ignore[union-attr]
        == "52f9cd717c8f"
    )
    nineteenth = script.get_revision(_NINETEENTH_MERGE)
    assert nineteenth is not None
    assert set(nineteenth._all_down_revisions) == {
        _MAIN_NINETEENTH,
        _EIGHTEENTH_MERGE,
    }
    assert (
        script.get_revision(_MAIN_NINETEENTH).down_revision  # type: ignore[union-attr]
        == _AFTER_SEVENTEENTH[-1]
    )
    eighteenth = script.get_revision(_EIGHTEENTH_MERGE)
    assert eighteenth is not None
    assert set(eighteenth._all_down_revisions) == {
        _AFTER_SEVENTEENTH[-1],
        _TARGET_ROOM_ID,
    }
    assert (
        script.get_revision(_TARGET_ROOM_ID).down_revision  # type: ignore[union-attr]
        == _TARGET_ROOM_ID_PARENT
    )
    # Ours after the seventeenth merge, a straight line down to it; it joins
    # the last of ours after the sixteenth with the support requests revision.
    below = _SEVENTEENTH_MERGE
    for revision in _AFTER_SEVENTEENTH:
        after_seventeenth = script.get_revision(revision)
        assert (
            after_seventeenth is not None and after_seventeenth.down_revision == below
        )
        below = revision
    seventeenth = script.get_revision(_SEVENTEENTH_MERGE)
    assert seventeenth is not None
    assert set(seventeenth._all_down_revisions) == {
        _AFTER_SIXTEENTH[-1],
        _SUPPORT_REQUESTS,
    }
    assert (
        script.get_revision(_SUPPORT_REQUESTS).down_revision  # type: ignore[union-attr]
        == _SUPPORT_REQUESTS_PARENT
    )
    below = _SIXTEENTH_MERGE
    for revision in _AFTER_SIXTEENTH:
        after_sixteenth = script.get_revision(revision)
        assert after_sixteenth is not None and after_sixteenth.down_revision == below
        below = revision
    sixteenth = script.get_revision(_SIXTEENTH_MERGE)
    assert sixteenth is not None
    assert set(sixteenth._all_down_revisions) == {_AFTER_FIFTEENTH[-1], _MAIN_SIXTEENTH}
    assert script.get_revision(_MAIN_SIXTEENTH).down_revision == _FIFTEENTH_MERGE  # type: ignore[union-attr]
    below = _FIFTEENTH_MERGE
    for revision in _AFTER_FIFTEENTH:
        after_fifteenth = script.get_revision(revision)
        assert after_fifteenth is not None and after_fifteenth.down_revision == below
        below = revision
    fifteenth = script.get_revision(_FIFTEENTH_MERGE)
    assert fifteenth is not None
    assert set(fifteenth._all_down_revisions) == {_FOURTEENTH_MERGE, _MAIN_FIFTEENTH}
    assert script.get_revision(_MAIN_FIFTEENTH).down_revision == _MAIN_FOURTEENTH[-1]  # type: ignore[union-attr]
    fourteenth = script.get_revision(_FOURTEENTH_MERGE)
    assert fourteenth is not None
    assert set(fourteenth._all_down_revisions) == {
        _AFTER_THIRTEENTH[-1],
        _MAIN_FOURTEENTH[-1],
    }
    assert script.get_revision(_MAIN_FOURTEENTH[0]).down_revision == _MAIN_THIRTEENTH  # type: ignore[union-attr]
    counts = script.get_revision(_AFTER_THIRTEENTH[0])
    assert counts is not None and counts.down_revision == _THIRTEENTH_MERGE
    thirteenth = script.get_revision(_THIRTEENTH_MERGE)
    assert thirteenth is not None
    assert set(thirteenth._all_down_revisions) == {_AFTER_MERGE[-1], _MAIN_THIRTEENTH}
    main_thirteenth = script.get_revision(_MAIN_THIRTEENTH)
    assert main_thirteenth is not None
    assert main_thirteenth.down_revision == _MAIN_TWELFTH[-1]
    after = script.get_revision(_AFTER_MERGE[0])
    assert after is not None and after.down_revision == _TWELFTH_MERGE
    suspended = script.get_revision(_AFTER_MERGE[1])
    assert suspended is not None and suspended.down_revision == _AFTER_MERGE[0]
    pool = script.get_revision(_AFTER_MERGE[2])
    assert pool is not None and pool.down_revision == _AFTER_MERGE[1]
    twelfth = script.get_revision(_TWELFTH_MERGE)
    assert twelfth is not None
    assert set(twelfth._all_down_revisions) == {_ELEVENTH_MERGE, _MAIN_TWELFTH[-1]}
    eleventh = script.get_revision(_ELEVENTH_MERGE)
    assert eleventh is not None
    assert set(eleventh._all_down_revisions) == {_TENTH_MERGE, _ELEVENTH_MAIN_HEAD}
    tenth = script.get_revision(_TENTH_MERGE)
    assert tenth is not None
    assert set(tenth._all_down_revisions) == {_NINTH_MERGE, _TENTH_MAIN_HEAD}
    head = script.get_revision(_NINTH_MERGE)
    assert head is not None
    assert set(head._all_down_revisions) == {_EIGHTH_MAIN_MERGE, _MAIN_ARCHIVE_HEAD}
    eighth = script.get_revision(_EIGHTH_MAIN_MERGE)
    assert eighth is not None
    assert set(eighth._all_down_revisions) == {_SEVENTH_MAIN_MERGE, _EIGHTH_MAIN_HEAD}
    seventh = script.get_revision(_SEVENTH_MAIN_MERGE)
    assert seventh is not None
    assert set(seventh._all_down_revisions) == {_SIXTH_MAIN_MERGE, _SEVENTH_MAIN_HEAD}
    sixth = script.get_revision(_SIXTH_MAIN_MERGE)
    assert sixth is not None
    assert set(sixth._all_down_revisions) == {_FIFTH_MAIN_MERGE, _SIXTH_MAIN_HEAD}
    fifth = script.get_revision(_FIFTH_MAIN_MERGE)
    assert fifth is not None
    assert set(fifth._all_down_revisions) == {_FOURTH_MAIN_MERGE, _FIFTH_MAIN_HEAD}
    fourth = script.get_revision(_FOURTH_MAIN_MERGE)
    assert fourth is not None
    assert set(fourth._all_down_revisions) == {_THIRD_MAIN_MERGE, _FOURTH_MAIN_HEAD}
    third = script.get_revision(_THIRD_MAIN_MERGE)
    assert third is not None
    assert set(third._all_down_revisions) == {_SECOND_MAIN_MERGE, _THIRD_MAIN_HEAD}
    merge = script.get_revision(_SECOND_MAIN_MERGE)
    assert merge is not None
    assert set(merge._all_down_revisions) == {_FIRST_MAIN_MERGE, _SECOND_MAIN_HEAD}
    first = script.get_revision(_FIRST_MAIN_MERGE)
    assert first is not None
    assert set(first._all_down_revisions) == {_UPSTREAM_MERGE, _MAIN_HEAD}
    upstream_merge = script.get_revision(_UPSTREAM_MERGE)
    assert upstream_merge is not None
    assert set(upstream_merge._all_down_revisions) == {
        "9d41b7e2c6a3",
        _OURS_AFTER_TEST_SERVER,
    }


def test_only_a_revision_with_one_parent_is_marked_expand_only() -> None:
    """`record_expand_only` records a revision with its one parent, so a merge
    marked `expand_only` would fail every real upgrade through it."""
    marked_merges = [
        script.revision
        for script in _script().walk_revisions()
        if getattr(script.module, "expand_only", False)
        and len(script._all_down_revisions) != 1
    ]
    assert marked_merges == []


async def test_a_fresh_database_upgrades_to_the_head(postgres_url: str) -> None:
    engine = await _empty_engine(postgres_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_HEAD))
        assert await _version(engine) == [_HEAD]
        assert await _missing(engine) == []
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS)
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_the_test_servers_database_upgrades_through_both_chains(
    postgres_url: str,
) -> None:
    """Stopped at `a90e3df4fe3f`, as the test server was: the next upgrade runs
    our `e11b7c3d9a2f`, all 12 of upstream's and their merge, main's 8 and the
    merge with main, main's next 10 and the second merge, main's
    `95b5d17f4519` and the third merge, main's next 6 and the fourth merge,
    main's next 3 and the head, and nothing else."""
    engine = await _engine(postgres_url, _TEST_SERVER)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_TEST_SERVER))
        assert await _version(engine) == [_TEST_SERVER]
        # Nothing of upstream's new work, nor our last revision, is there yet.
        assert len(await _missing(engine)) == len(_OBJECTS)

        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert set(ran) == {
            *_UPSTREAM,
            _OURS_AFTER_TEST_SERVER,
            _UPSTREAM_MERGE,
            *_MAIN,
            _FIRST_MAIN_MERGE,
            *_MAIN_AGAIN,
            _SECOND_MAIN_MERGE,
            _THIRD_MAIN_HEAD,
            _THIRD_MAIN_MERGE,
            *_MAIN_FOURTH,
            _FOURTH_MAIN_MERGE,
            *_MAIN_FIFTH,
            _FIFTH_MAIN_MERGE,
            _SIXTH_MAIN_HEAD,
            _SIXTH_MAIN_MERGE,
            _SEVENTH_MAIN_HEAD,
            _SEVENTH_MAIN_MERGE,
            _EIGHTH_MAIN_HEAD,
            _EIGHTH_MAIN_MERGE,
            *_MAIN_NINTH,
            _NINTH_MERGE,
        }
        assert (
            len(ran)
            == len(_UPSTREAM)
            + len(_MAIN)
            + len(_MAIN_AGAIN)
            + len(_MAIN_FOURTH)
            + len(_MAIN_FIFTH)
            + len(_MAIN_NINTH)
            + 15
        )
        assert ran[-1] == _NINTH_MERGE
        assert await _version(engine) == [_NINTH_MERGE]
        # Everything but main's later device hash, which comes after it.
        assert await _missing(engine) == [
            f"{_ELEVENTH_MAIN_HEAD}: agent_controllers.device_hash"
        ]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_first_merge_runs_mains_ten_then_the_merges(
    postgres_url: str,
) -> None:
    """At `f3b937246dcd`, as the test server is since 9 November: the next
    upgrade runs main's ten revisions and the second merge, then main's
    `95b5d17f4519`, the third merge, main's next 6, the fourth merge, main's
    next 3 and the head, and nothing else."""
    engine = await _engine(postgres_url, _FIRST_MAIN_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_FIRST_MAIN_MERGE))
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        # Main's ten are one line, so run in order. `_SECOND_MAIN_MERGE` and
        # `_THIRD_MAIN_HEAD` both follow `_SECOND_MAIN_HEAD`, and nothing fixes
        # which of the two runs first, nor how the merges and main's later
        # revisions interleave; main's 6 and 3 keep their order, and the head
        # comes last.
        assert ran[: len(_MAIN_AGAIN)] == list(_MAIN_AGAIN)
        assert set(ran[len(_MAIN_AGAIN) : -1]) == {
            _SECOND_MAIN_MERGE,
            _THIRD_MAIN_HEAD,
            _THIRD_MAIN_MERGE,
            *_MAIN_FOURTH,
            _FOURTH_MAIN_MERGE,
            *_MAIN_FIFTH,
            _FIFTH_MAIN_MERGE,
            _SIXTH_MAIN_HEAD,
            _SIXTH_MAIN_MERGE,
            _SEVENTH_MAIN_HEAD,
            _SEVENTH_MAIN_MERGE,
            _EIGHTH_MAIN_HEAD,
            _EIGHTH_MAIN_MERGE,
            *_MAIN_NINTH,
        }
        assert [r for r in ran if r in _MAIN_FOURTH] == list(_MAIN_FOURTH)
        assert [r for r in ran if r in _MAIN_FIFTH] == list(_MAIN_FIFTH)
        assert (
            len(ran)
            == len(_MAIN_AGAIN)
            + len(_MAIN_FOURTH)
            + len(_MAIN_FIFTH)
            + len(_MAIN_NINTH)
            + 12
        )
        assert ran[-1] == _NINTH_MERGE
        assert await _version(engine) == [_NINTH_MERGE]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_second_merge_runs_mains_index_then_the_head(
    postgres_url: str,
) -> None:
    """At `31ab60609360`: the next upgrade runs main's `95b5d17f4519`, the
    third merge and main's next 6, the fourth merge and main's next 3, then
    the head, and nothing else."""
    engine = await _engine(postgres_url, _SECOND_MAIN_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_SECOND_MAIN_MERGE))
        assert await _version(engine) == [_SECOND_MAIN_MERGE]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert ran[0] == _THIRD_MAIN_HEAD
        assert set(ran[1:-1]) == {
            _THIRD_MAIN_MERGE,
            *_MAIN_FOURTH,
            _FOURTH_MAIN_MERGE,
            *_MAIN_FIFTH,
            _FIFTH_MAIN_MERGE,
            _SIXTH_MAIN_HEAD,
            _SIXTH_MAIN_MERGE,
            _SEVENTH_MAIN_HEAD,
            _SEVENTH_MAIN_MERGE,
            _EIGHTH_MAIN_HEAD,
            _EIGHTH_MAIN_MERGE,
            *_MAIN_NINTH,
        }
        assert [r for r in ran if r in _MAIN_FOURTH] == list(_MAIN_FOURTH)
        assert [r for r in ran if r in _MAIN_FIFTH] == list(_MAIN_FIFTH)
        assert len(ran) == len(_MAIN_FOURTH) + len(_MAIN_FIFTH) + len(_MAIN_NINTH) + 11
        assert ran[-1] == _NINTH_MERGE
        assert await _version(engine) == [_NINTH_MERGE]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_third_merge_runs_mains_six_then_the_head(
    postgres_url: str,
) -> None:
    """At `9b1630d39363`, the hosted-agents v2 head before the fourth merge: the
    next upgrade runs main's six revisions in order, then the fourth merge and
    main's next 3, then the head, and the stop-reason check then allows both
    chains' values."""
    engine = await _engine(postgres_url, _THIRD_MAIN_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_THIRD_MAIN_MERGE))
        assert await _version(engine) == [_THIRD_MAIN_MERGE]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert ran[: len(_MAIN_FOURTH)] == list(_MAIN_FOURTH)
        assert set(ran[len(_MAIN_FOURTH) : -1]) == {
            _FOURTH_MAIN_MERGE,
            *_MAIN_FIFTH,
            _FIFTH_MAIN_MERGE,
            _SIXTH_MAIN_HEAD,
            _SIXTH_MAIN_MERGE,
            _SEVENTH_MAIN_HEAD,
            _SEVENTH_MAIN_MERGE,
            _EIGHTH_MAIN_HEAD,
            _EIGHTH_MAIN_MERGE,
            *_MAIN_NINTH,
        }
        assert [r for r in ran if r in _MAIN_FIFTH] == list(_MAIN_FIFTH)
        assert ran[-1] == _NINTH_MERGE
        assert await _version(engine) == [_NINTH_MERGE]
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS) - {
            "migration",
            "suspended",
        }
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_fourth_merge_runs_mains_three_then_the_head(
    postgres_url: str,
) -> None:
    """At `31f9c357ce29`, the hosted-agents v2 head before the fifth merge: the
    next upgrade runs main's three revisions in order, then the fifth merge and
    main's `c8e4a1f7d392`, then the head, and nothing else, leaving main's new
    `cloud_machines.first_ready_at`."""
    engine = await _engine(postgres_url, _FOURTH_MAIN_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_FOURTH_MAIN_MERGE))
        assert await _version(engine) == [_FOURTH_MAIN_MERGE]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert ran[: len(_MAIN_FIFTH)] == list(_MAIN_FIFTH)
        assert set(ran[len(_MAIN_FIFTH) : -1]) == {
            _FIFTH_MAIN_MERGE,
            _SIXTH_MAIN_HEAD,
            _SIXTH_MAIN_MERGE,
            _SEVENTH_MAIN_HEAD,
            _SEVENTH_MAIN_MERGE,
            _EIGHTH_MAIN_HEAD,
            _EIGHTH_MAIN_MERGE,
            *_MAIN_NINTH,
        }
        assert ran[-1] == _NINTH_MERGE
        assert await _version(engine) == [_NINTH_MERGE]
        async with engine.begin() as connection:
            first_ready = (
                await connection.execute(
                    text(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_name = 'cloud_machines' "
                        "AND column_name = 'first_ready_at'"
                    )
                )
            ).scalar_one()
        assert first_ready == 1
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS) - {
            "migration",
            "suspended",
        }
    finally:
        await engine.dispose()
        await _drop(postgres_url)


@pytest.mark.parametrize(
    ("start", "first", "middle"),
    [
        # At the hosted-agents v2 head before the sixth merge: main's
        # `c8e4a1f7d392`, then the sixth merge and main's `b7e2c4a9d1f6`.
        pytest.param(
            _FIFTH_MAIN_MERGE,
            _SIXTH_MAIN_HEAD,
            {
                _SIXTH_MAIN_MERGE,
                _SEVENTH_MAIN_HEAD,
                _SEVENTH_MAIN_MERGE,
                _EIGHTH_MAIN_HEAD,
                _EIGHTH_MAIN_MERGE,
                *_MAIN_NINTH,
            },
            id="fifth-merge-runs-mains-link-prompts",
        ),
        # At the head before the seventh merge: main's `b7e2c4a9d1f6`, then
        # the seventh merge and main's `c5d1e8f3a6b2`.
        pytest.param(
            _SIXTH_MAIN_MERGE,
            _SEVENTH_MAIN_HEAD,
            {_SEVENTH_MAIN_MERGE, _EIGHTH_MAIN_HEAD, _EIGHTH_MAIN_MERGE, *_MAIN_NINTH},
            id="sixth-merge-runs-mains-room-visibility",
        ),
        # At the head before the eighth merge: main's `c5d1e8f3a6b2`, then
        # the eighth merge and main's next five.
        pytest.param(
            _SEVENTH_MAIN_MERGE,
            _EIGHTH_MAIN_HEAD,
            {_EIGHTH_MAIN_MERGE, *_MAIN_NINTH},
            id="seventh-merge-runs-mains-grant-revisions",
        ),
    ],
)
async def test_a_database_at_a_merge_runs_mains_next_then_the_head(
    postgres_url: str, start: str, first: str, middle: set[str]
) -> None:
    """At a hosted-agents v2 head before a later merge: the next upgrade runs
    main's revision that merge joins first, then the revisions after it (main's
    five in their order), then the head, and nothing else."""
    engine = await _engine(postgres_url, start)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(start))
        assert await _version(engine) == [start]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert ran[0] == first
        assert set(ran[1:-1]) == middle
        assert [r for r in ran if r in _MAIN_NINTH] == list(_MAIN_NINTH)
        assert ran[-1] == _NINTH_MERGE
        assert await _version(engine) == [_NINTH_MERGE]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_eighth_merge_runs_mains_five_then_the_head(
    postgres_url: str,
) -> None:
    """At `97c1c62e3ca3`, the hosted-agents v2 head the test servers are stamped
    at: the next upgrade runs main's five revisions in order, then the head,
    and nothing else."""
    engine = await _engine(postgres_url, _EIGHTH_MAIN_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_EIGHTH_MAIN_MERGE))
        assert await _version(engine) == [_EIGHTH_MAIN_MERGE]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert ran == [*_MAIN_NINTH, _NINTH_MERGE]
        assert await _version(engine) == [_NINTH_MERGE]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_mains_head_takes_hosted_v2_then_the_head(
    postgres_url: str,
) -> None:
    """At main's own head `e2c7a94f1b38`, as a server on main is: the next
    upgrade runs the hosted-agents v2 chain and the merges, ends at the head,
    and leaves v2's columns and the stop-reason check's values in place."""
    engine = await _engine(postgres_url, _MAIN_ARCHIVE_HEAD)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_MAIN_ARCHIVE_HEAD))
        assert await _version(engine) == [_MAIN_ARCHIVE_HEAD]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE, ran))
        assert ran[-1] == _NINTH_MERGE
        assert _MAIN_ARCHIVE_HEAD not in ran
        assert not set(ran) & set(_MAIN_NINTH)
        assert await _version(engine) == [_NINTH_MERGE]
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS) - {
            "migration",
            "suspended",
        }
        async with engine.begin() as connection:
            columns = {
                (row.table_name, row.column_name)
                for row in await connection.execute(
                    text(
                        "SELECT table_name, column_name FROM information_schema.columns "
                        "WHERE (table_name, column_name) IN "
                        "(('users', 'hosted_paused_at'), "
                        "('tenant_members', 'hosted_enabled'), "
                        "('agent_controllers', 'revoked_by'))"
                    )
                )
            }
        assert columns == {
            ("users", "hosted_paused_at"),
            ("tenant_members", "hosted_enabled"),
            ("agent_controllers", "revoked_by"),
        }
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_ninth_merge_runs_mains_seven_then_the_head(
    postgres_url: str,
) -> None:
    """At `651ee78b6cbc`: the next upgrade runs main's seven revisions, in
    order, then the tenth merge and main's device hash (in either order, as
    neither depends on the other), then the eleventh merge and main's three
    (which follow its device hash), then the twelfth merge and ours after it,
    and nothing else."""
    engine = await _engine(postgres_url, _NINTH_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_NINTH_MERGE))
        assert await _version(engine) == [_NINTH_MERGE]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_HEAD, ran))
        ran = _without_main_thirteenth(ran)
        assert ran[: len(_MAIN_TENTH)] == list(_MAIN_TENTH)
        assert set(ran[len(_MAIN_TENTH) :]) == {
            _TENTH_MERGE,
            _ELEVENTH_MAIN_HEAD,
            _ELEVENTH_MERGE,
            *_MAIN_TWELFTH,
            _TWELFTH_MERGE,
            *_AFTER_MERGE,
        }
        assert len(ran) == len(_MAIN_TENTH) + 4 + len(_MAIN_TWELFTH) + len(_AFTER_MERGE)
        assert [r for r in ran if r in _MAIN_TWELFTH] == list(_MAIN_TWELFTH)
        assert ran[-1 - len(_AFTER_MERGE) :] == [_TWELFTH_MERGE, *_AFTER_MERGE]
        assert await _version(engine) == [_HEAD]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_mains_new_head_takes_hosted_v2_then_the_head(
    postgres_url: str,
) -> None:
    """At main's `e5b2c8d4f1a7`, as a server on main is: the next upgrade runs
    the hosted agents v2 chain and its merges, none of main's revisions again,
    and the head last."""
    engine = await _engine(postgres_url, _TENTH_MAIN_HEAD)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_TENTH_MAIN_HEAD))
        assert await _version(engine) == [_TENTH_MAIN_HEAD]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_HEAD, ran))
        assert ran[-1] == _HEAD
        assert _NINTH_MERGE in ran
        assert not set(ran) & {*_MAIN_NINTH, *_MAIN_TENTH}
        assert await _version(engine) == [_HEAD]
        assert await _missing(engine) == []
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_twelfth_merge_runs_ours_after_it(
    postgres_url: str,
) -> None:
    """At `d9e4b7a2c615`: the next upgrade runs our revisions after it, in
    order, and nothing else, and the stop-reason check then also allows the
    move's hold and a suspended owner's stop."""
    engine = await _engine(postgres_url, _TWELFTH_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_TWELFTH_MERGE))
        assert await _version(engine) == [_TWELFTH_MERGE]
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS) - {
            "migration",
            "suspended",
        }
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade("head", ran))
        assert _without_main_thirteenth(ran) == list(_AFTER_MERGE)
        assert await _version(engine) == [_HEAD]
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS)
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_tenth_merge_runs_mains_device_hash_then_the_head(
    postgres_url: str,
) -> None:
    """At `efd7dfbd0bb7`: an upgrade to the eleventh merge runs main's
    `f3a9c1d7e2b4`, then that merge, and nothing else."""
    engine = await _engine(postgres_url, _TENTH_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_TENTH_MERGE))
        assert await _version(engine) == [_TENTH_MERGE]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_ELEVENTH_MERGE, ran))
        assert ran == [_ELEVENTH_MAIN_HEAD, _ELEVENTH_MERGE]
        assert await _version(engine) == [_ELEVENTH_MERGE]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_mains_device_hash_head_takes_hosted_v2_then_the_head(
    postgres_url: str,
) -> None:
    """At main's `f3a9c1d7e2b4`, as a server on main is now: the next upgrade
    runs the hosted agents v2 chain and its merges, none of main's revisions
    again, and the head last, with nothing missing."""
    engine = await _engine(postgres_url, _ELEVENTH_MAIN_HEAD)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_ELEVENTH_MAIN_HEAD))
        assert await _version(engine) == [_ELEVENTH_MAIN_HEAD]
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_HEAD, ran))
        assert ran[-1] == _HEAD
        assert {_NINTH_MERGE, _TENTH_MERGE, _ELEVENTH_MERGE} <= set(ran)
        assert not set(ran) & {*_MAIN_NINTH, *_MAIN_TENTH, _ELEVENTH_MAIN_HEAD}
        assert await _version(engine) == [_HEAD]
        assert await _missing(engine) == []
    finally:
        await engine.dispose()
        await _drop(postgres_url)


@pytest.mark.parametrize("stop_reason", ["paused", "turned_off"])
async def test_a_v2_box_still_held_refuses_the_upgrade_until_it_is_lifted(
    postgres_url: str, stop_reason: str
) -> None:
    """The known limit of joining the two chains: main's `e3b8d1f6a2c4` sets
    the stop-reason check to its own values and runs before the head, so a
    database that ran hosted agents v2 and still has a box paused or turned off
    refuses the upgrade, and stays where it was. Once the box is resumed or
    turned on (it sleeps as `idle`), the same upgrade goes through."""
    engine = await _engine(postgres_url, _THIRD_MAIN_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_THIRD_MAIN_MERGE))
            await connection.execute(
                text(
                    "INSERT INTO users (id, name, email, role) "
                    "VALUES ('u-held', 'Held', 'held@example.test', 'user')"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO cloud_machines (id, owner_id, state, desired_state, "
                    "stop_reason, active_at) VALUES ('m-held', 'u-held', 'stopped', "
                    "'stopped', :reason, now())"
                ),
                {"reason": stop_reason},
            )

        with pytest.raises(IntegrityError, match="ck_cloud_machine_stop_reason"):
            async with engine.begin() as connection:
                await connection.run_sync(_upgrade(_HEAD))
        assert await _version(engine) == [_THIRD_MAIN_MERGE]

        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "UPDATE cloud_machines SET stop_reason = 'idle' WHERE id = 'm-held'"
                )
            )
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_HEAD))
        assert await _version(engine) == [_HEAD]
        assert await _stop_reasons_allowed(engine) == set(_STOP_REASONS)
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def _stop_reasons_allowed(engine: AsyncEngine) -> set[str]:
    """The values of `_STOP_REASONS` that `ck_cloud_machine_stop_reason` names."""
    definition = await _scalar(
        engine,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'ck_cloud_machine_stop_reason'",
    )
    return {reason for reason in _STOP_REASONS if f"'{reason}'" in definition}


# Rows a database at `a90e3df4fe3f` may already hold, inserted as raw SQL in that
# revision's shape (`matrix_*` columns, every row in one workspace).
_SEED = (
    "INSERT INTO tenants (id, slug, name) VALUES ('t-mig', 't-mig', 'Mig')",
    "INSERT INTO users (id, name, email, role) VALUES "
    "('u-creator', 'Creator', 'creator@example.test', 'user'), "
    "('u-person', 'Person', 'person@example.test', 'user')",
    # A Console direct chat that another person has joined: upstream's
    # `d4e8a1c5b7f3` makes it a group. Beside it, one with nobody else in it,
    # which stays direct.
    "INSERT INTO rooms (id, matrix_room_id, name, description, tenant_id, channel_type, "
    "metadata, created_by) VALUES "
    "('r-joined', '!joined', 'Joined', '', 't-mig', 'direct', "
    """'{"chat_operation_id": "op-joined"}', 'u-creator'), """
    "('r-alone', '!alone', 'Alone', '', 't-mig', 'direct', "
    """'{"chat_operation_id": "op-alone"}', 'u-creator')""",
    "INSERT INTO clients (id, matrix_user_id, display_name, type, user_id, tenant_id) "
    "VALUES ('c-person', '@person', 'Person', 'member', 'u-person', 't-mig')",
    "INSERT INTO client_rooms (client_id, room_id, tenant_id) "
    "VALUES ('c-person', 'r-joined', 't-mig')",
    # A room with a document attached: upstream's `b7e2f4a91c35` makes deleting
    # the room take the attachment with it.
    "INSERT INTO rooms (id, matrix_room_id, name, description, tenant_id) "
    "VALUES ('r-docs', '!docs', 'Docs', '', 't-mig')",
    "INSERT INTO documents (id, name, description, instructions, content, "
    "read_visibility, write_visibility, tenant_id) "
    "VALUES ('d-one', 'Doc', '', '', 'text', 'private', 'private', 't-mig')",
    "INSERT INTO room_documents (room_id, document_id, tenant_id) "
    "VALUES ('r-docs', 'd-one', 't-mig')",
)


async def _scalar(engine: AsyncEngine, sql: str) -> Any:
    async with engine.begin() as connection:
        return (await connection.execute(text(sql))).scalar_one()


async def test_rows_already_there_come_through_upstreams_data_changes(
    postgres_url: str,
) -> None:
    """The test server's database holds rows, so the upgrade from
    `a90e3df4fe3f` is checked with some in place, for the two upstream revisions
    that act on existing data."""
    engine = await _engine(postgres_url, _TEST_SERVER)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_TEST_SERVER))
            for statement in _SEED:
                await connection.execute(text(statement))

        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_HEAD))
        assert await _version(engine) == [_HEAD]

        # `d4e8a1c5b7f3`: the joined chat is now a group; the other stays direct.
        assert (
            await _scalar(
                engine, "SELECT channel_type FROM rooms WHERE id = 'r-joined'"
            )
            == "channel_private"
        )
        assert (
            await _scalar(engine, "SELECT channel_type FROM rooms WHERE id = 'r-alone'")
            == "direct"
        )

        # `b7e2f4a91c35`: deleting the room now removes its attachment row, and
        # leaves the document itself.
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM rooms WHERE id = 'r-docs'"))
        assert (
            await _scalar(
                engine, "SELECT count(*) FROM room_documents WHERE room_id = 'r-docs'"
            )
            == 0
        )
        assert (
            await _scalar(engine, "SELECT count(*) FROM documents WHERE id = 'd-one'")
            == 1
        )
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_the_eleventh_merge_runs_mains_three_then_ours(
    postgres_url: str,
) -> None:
    """At `850587725db3`: the next upgrade runs main's three, the twelfth
    merge, then ours after it, and nothing else."""
    engine = await _engine(postgres_url, _ELEVENTH_MERGE)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(_ELEVENTH_MERGE))
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade("head", ran))
        assert _without_main_thirteenth(ran) == [
            *_MAIN_TWELFTH,
            _TWELFTH_MERGE,
            *_AFTER_MERGE,
        ]
        assert await _version(engine) == [_HEAD]
    finally:
        await engine.dispose()
        await _drop(postgres_url)


async def test_a_database_at_target_room_id_upgrades_to_head_and_runs_mains_two_revisions(
    postgres_url: str,
) -> None:
    """A database already at `c8f1a2b4d903` (branched off `3b7e1c9a5d24`)
    upgrades to `head` through the merge migration and gets main's two newer
    revisions (`44f12dc6c6a7` and `52f9cd717c8f`)."""
    engine = await _engine(postgres_url, _TARGET_ROOM_ID)
    try:
        ran: list[str] = []
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade("head", ran))
        assert ran[-1] == _HEAD
        assert set(ran) == {
            "44f12dc6c6a7",
            "52f9cd717c8f",
            _EIGHTEENTH_MERGE,
            _MAIN_NINETEENTH,
            _NINETEENTH_MERGE,
            _ROOM_USER_SKILLS,
            _ROOM_SKILLS_MERGE,
            _TWENTIETH_MERGE,
            *_AFTER_NINETEENTH,
            _TWENTY_FIRST_MERGE,
            *_AFTER_TWENTY_FIRST,
            _TWENTY_SECOND_MERGE,
            *_AFTER_TWENTY_SECOND,
            _TWENTY_THIRD_MERGE,
            *_AFTER_TWENTY_THIRD,
        }
        assert await _version(engine) == [_HEAD]
        assert (
            await _scalar(
                engine,
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'collaboration_bridges' "
                "AND column_name = 'adapter_state'",
            )
            == 1
        )
        assert (
            await _scalar(
                engine,
                "SELECT count(*) FROM pg_indexes "
                "WHERE tablename = 'session_activity_items' "
                "AND indexname = 'ix_session_activity_items_running_turns'",
            )
            == 1
        )
        assert (
            await _scalar(
                engine,
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'session_activity_items' "
                "AND column_name = 'target_room_id'",
            )
            == 1
        )
    finally:
        await engine.dispose()
        await _drop(postgres_url)
