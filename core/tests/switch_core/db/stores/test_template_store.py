"""The template registry's storage layer, against real Postgres.

The load-bearing property is that a document survives storage untouched: the
registry keeps templates for formats it does not parse, so anything it does to
the bytes on the way in or out is a bug.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import Principal
from switch_core.db.models import Template, TemplateRunRecord, User
from switch_core.db.stores.template_store import (
    KEEP,
    REPORTED_RUN_WINDOW,
    TemplateNameTaken,
    TemplateStore,
)

_STORE = TemplateStore()

# A document with a params block, CRLF line endings, trailing whitespace, tabs,
# unicode and no trailing newline — every one of which a "helpful" normaliser
# would quietly rewrite.
_AWKWARD_DOCUMENT = (
    "params:\r\n"
    "  owner:\r\n"
    "    type: string\r\n"
    "\tdescription: tab-indented on purpose   \r\n"
    "room:\r\n"
    '  name: "{owner} — café ☕"\r\n'
    "  description: |\n"
    "    trailing spaces follow:   \n"
    "    and a tab:\there\n"
    "  agents: []"
)


async def _make_user(session: AsyncSession, name: str) -> User:
    user = User(name=name, email=f"{name}@test", role="user", password_hash="x")
    session.add(user)
    await session.flush()
    return user


async def _make_template(
    session: AsyncSession,
    *,
    owner_id: str,
    name: str,
    description: str = "d",
    kind: str = "room",
    content: str = "room:\n  name: r\n",
) -> Template:
    return await _STORE.create(
        session,
        Template(
            owner_id=owner_id,
            name=name,
            description=description,
            kind=kind,
            content=content,
        ),
    )


class TestTemplateStoreRoundTrip:
    async def test_document_is_stored_byte_identical(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(
                session, owner_id=owner.id, name="awkward", content=_AWKWARD_DOCUMENT
            )
            await session.commit()

        # A second session, so the assertion reads from Postgres rather than
        # from the identity map that just wrote it.
        async with session_factory() as session:
            fetched = await _STORE.get(session, created.id)
            assert fetched is not None
            assert fetched.content == _AWKWARD_DOCUMENT

    async def test_a_document_the_server_cannot_parse_is_still_stored(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Kind-agnostic storage: unknown kinds and unparseable text both keep."""
        garbage = "this: is: not: valid: yaml: at: all\n\t- [unclosed"
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(
                session,
                owner_id=owner.id,
                name="future-format",
                kind="constellation",
                content=garbage,
            )
            await session.commit()

        async with session_factory() as session:
            fetched = await _STORE.get(session, created.id)
            assert fetched is not None
            assert fetched.content == garbage
            assert fetched.kind == "constellation"

    async def test_new_template_starts_at_version_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(session, owner_id=owner.id, name="t")
            await session.commit()
            await session.refresh(created)
            assert created.version == 1


class TestTemplateStoreListing:
    async def test_listing_reports_size_without_reading_the_document(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A catalogue row carries a byte count, not the bytes.

        Measured by Postgres, so listing a thousand templates does not drag a
        thousand documents through it — and measured in bytes, so it agrees
        with the upload limit rather than undercounting multibyte text.
        """
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await _make_template(
                session, owner_id=owner.id, name="coffee", content="☕" * 10
            )

            (row,) = await _STORE.list_all(
                session, viewer=Principal("", is_admin=True, is_operator=True)
            )
            assert row.size_bytes == 30
            assert not hasattr(row, "content")

    async def test_lists_templates_from_every_owner(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The registry is a server-wide catalogue, not a per-user shelf."""
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            bob = await _make_user(session, "bob")
            await _make_template(session, owner_id=alice.id, name="alice-room")
            await _make_template(session, owner_id=bob.id, name="bob-room")

            listed = {
                t.name
                for t in await _STORE.list_all(
                    session, viewer=Principal("", is_admin=True, is_operator=True)
                )
            }
            assert listed == {"alice-room", "bob-room"}

    async def test_search_matches_name_and_description(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await _make_template(
                session, owner_id=owner.id, name="deploy-room", description="unrelated"
            )
            await _make_template(
                session,
                owner_id=owner.id,
                name="unrelated",
                description="for DEPLOYing things",
            )
            await _make_template(
                session, owner_id=owner.id, name="other", description="nothing here"
            )

            hits = {
                t.name
                for t in await _STORE.list_all(
                    session,
                    viewer=Principal("", is_admin=True, is_operator=True),
                    query="deploy",
                )
            }
            assert hits == {"deploy-room", "unrelated"}

    async def test_search_treats_wildcards_as_literal_text(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """`%` is a character someone typed, not a match-everything operator."""
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await _make_template(session, owner_id=owner.id, name="100%-coverage")
            await _make_template(session, owner_id=owner.id, name="plain")

            hits = {
                t.name
                for t in await _STORE.list_all(
                    session,
                    viewer=Principal("", is_admin=True, is_operator=True),
                    query="%",
                )
            }
            assert hits == {"100%-coverage"}

    async def test_filters_by_kind_and_owner(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            bob = await _make_user(session, "bob")
            await _make_template(session, owner_id=alice.id, name="a-room", kind="room")
            await _make_template(
                session, owner_id=alice.id, name="a-group", kind="group"
            )
            await _make_template(session, owner_id=bob.id, name="b-room", kind="room")

            by_kind = {
                t.name
                for t in await _STORE.list_all(
                    session,
                    viewer=Principal("", is_admin=True, is_operator=True),
                    kind="room",
                )
            }
            assert by_kind == {"a-room", "b-room"}

            by_owner = {
                t.name
                for t in await _STORE.list_all(
                    session,
                    viewer=Principal("", is_admin=True, is_operator=True),
                    owner_id=alice.id,
                )
            }
            assert by_owner == {"a-room", "a-group"}


class TestTemplateStoreDocuments:
    async def test_reads_the_documents_asked_for_with_their_revision(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            wanted = await _make_template(
                session, owner_id=owner.id, name="wanted", content="agent:\n  name: a\n"
            )
            await _make_template(session, owner_id=owner.id, name="other")
            await _STORE.update_fields(
                session, wanted.id, content="agent:\n  name: b\n"
            )

            assert await _STORE.documents(session, [wanted.id, "missing"]) == [
                (wanted.id, 2, "agent:\n  name: b\n")
            ]
            assert await _STORE.documents(session, []) == []


class TestTemplateStoreRuns:
    async def test_counts_each_template_s_runs_and_keeps_the_latest(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            for _ in range(3):
                await _STORE.record_run(session, "official:switch-expert", run_by=None)
                # One transaction's `now()` is one instant: commit so each
                # run is stamped with its own.
                await session.commit()
            await _STORE.record_run(session, "t-1", run_by=None)
            await session.commit()

            stats = await _STORE.run_stats(
                session, ["official:switch-expert", "t-1", "never-run"]
            )

            assert set(stats) == {"official:switch-expert", "t-1"}
            assert stats["official:switch-expert"].count == 3
            assert stats["t-1"].count == 1
            assert (
                stats["official:switch-expert"].last_run_at < stats["t-1"].last_run_at
            )
            assert await _STORE.run_stats(session, []) == {}


class TestTemplateStoreReportedRuns:
    """A report of a run is only a report, so a person's counts at most once
    per template in `REPORTED_RUN_WINDOW`; a run the server made counts
    always."""

    async def test_a_person_s_repeat_report_is_not_counted_within_the_window(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            bob = await _make_user(session, "bob")

            assert await _STORE.record_reported_run(session, "t-1", alice.id)
            assert not await _STORE.record_reported_run(session, "t-1", alice.id)
            # Someone else's run, and another template, are runs of their own.
            assert await _STORE.record_reported_run(session, "t-1", bob.id)
            assert await _STORE.record_reported_run(session, "t-2", alice.id)
            await session.commit()

            assert await _STORE.run_count(session, "t-1") == 2
            assert await _STORE.run_count(session, "t-2") == 1

    async def test_a_report_counts_again_once_the_window_has_passed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            assert await _STORE.record_reported_run(session, "t-1", alice.id)
            await session.execute(
                update(TemplateRunRecord).values(
                    created_at=TemplateRunRecord.created_at
                    - REPORTED_RUN_WINDOW
                    - REPORTED_RUN_WINDOW
                )
            )

            assert await _STORE.record_reported_run(session, "t-1", alice.id)
            assert await _STORE.run_count(session, "t-1") == 2

    async def test_a_run_the_server_counted_for_a_person_is_not_counted_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            bob = await _make_user(session, "bob")
            await _STORE.record_run(session, "t-1", run_by=alice.id)
            # An agent's run names nobody, so it stands in no one's way.
            await _STORE.record_run(session, "t-2", run_by=None)

            assert not await _STORE.record_reported_run(session, "t-1", alice.id)
            assert await _STORE.record_reported_run(session, "t-1", bob.id)
            assert await _STORE.record_reported_run(session, "t-2", alice.id)
            # The server's own runs count every time: they happened.
            await _STORE.record_run(session, "t-1", run_by=alice.id)

            assert await _STORE.run_count(session, "t-1") == 3
            assert await _STORE.run_count(session, "t-2") == 2

    async def test_reports_side_by_side_count_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            await session.commit()

        async def report() -> bool:
            async with session_factory() as session:
                counted = await _STORE.record_reported_run(session, "t-1", alice.id)
                await session.commit()
                return counted

        results = await asyncio.gather(*(report() for _ in range(5)))

        assert sorted(results) == [False, False, False, False, True]
        async with session_factory() as session:
            assert await _STORE.run_count(session, "t-1") == 1


class TestTemplateStoreUseCase:
    async def test_an_edit_keeps_sets_or_clears_the_use_case(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(session, owner_id=owner.id, name="t")
            assert created.use_case is None

            assert (
                await _STORE.update_fields(session, created.id, use_case="sales")
            ).use_case == "sales"
            assert (
                await _STORE.update_fields(session, created.id, description="x")
            ).use_case == "sales"
            assert (
                await _STORE.update_fields(session, created.id, use_case=KEEP)
            ).use_case == "sales"
            assert (
                await _STORE.update_fields(session, created.id, use_case=None)
            ).use_case is None

    async def test_the_database_refuses_a_use_case_outside_the_list(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await session.commit()
            with pytest.raises(IntegrityError, match="ck_templates_use_case"):
                await _STORE.create(
                    session,
                    Template(
                        owner_id=owner.id,
                        name="t",
                        description="",
                        kind="room",
                        content="room:\n  name: r\n",
                        use_case="finance",
                    ),
                )


class TestTemplateStoreNaming:
    async def test_one_owner_cannot_reuse_a_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await _make_template(session, owner_id=owner.id, name="deploy-room")

            with pytest.raises(
                TemplateNameTaken, match="already have a template named"
            ):
                await _make_template(session, owner_id=owner.id, name="deploy-room")

    async def test_a_clash_leaves_the_session_usable(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The savepoint's whole point: the caller can carry on after the error."""
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await _make_template(session, owner_id=owner.id, name="deploy-room")
            with pytest.raises(TemplateNameTaken):
                await _make_template(session, owner_id=owner.id, name="deploy-room")

            await _make_template(session, owner_id=owner.id, name="something-else")
            assert (
                len(
                    await _STORE.list_all(
                        session, viewer=Principal("", is_admin=True, is_operator=True)
                    )
                )
                == 2
            )

    async def test_two_owners_may_share_a_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            bob = await _make_user(session, "bob")
            await _make_template(session, owner_id=alice.id, name="deploy-room")
            await _make_template(session, owner_id=bob.id, name="deploy-room")

            assert (
                len(
                    await _STORE.list_all(
                        session, viewer=Principal("", is_admin=True, is_operator=True)
                    )
                )
                == 2
            )


class TestTemplateStoreUpdate:
    async def test_replacing_content_bumps_the_version(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(session, owner_id=owner.id, name="t")
            await session.commit()

            updated = await _STORE.update_fields(
                session, created.id, content="room:\n  name: changed\n"
            )
            assert updated.version == 2
            assert updated.content == "room:\n  name: changed\n"

    async def test_metadata_only_edit_leaves_the_version_alone(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(session, owner_id=owner.id, name="t")
            await session.commit()

            updated = await _STORE.update_fields(
                session, created.id, description="a better description"
            )
            assert updated.version == 1
            assert updated.description == "a better description"

    async def test_rewriting_identical_content_is_not_a_new_revision(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(
                session, owner_id=owner.id, name="t", content="room:\n  name: r\n"
            )
            await session.commit()

            updated = await _STORE.update_fields(
                session, created.id, content="room:\n  name: r\n"
            )
            assert updated.version == 1

    async def test_renaming_onto_a_name_you_already_use_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            await _make_template(session, owner_id=owner.id, name="taken")
            other = await _make_template(session, owner_id=owner.id, name="free")
            await session.commit()

            with pytest.raises(
                TemplateNameTaken, match="already have a template named"
            ):
                await _STORE.update_fields(session, other.id, name="taken")

    async def test_server_computed_timestamps_are_readable_after_an_update(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """`updated_at` is set by Postgres, so a flush leaves it expired.

        Reading it later would lazy-load, and a lazy load from synchronous code
        raises MissingGreenlet instead of returning a timestamp — so the store
        has to hand back a row that is fully loaded.
        """
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(session, owner_id=owner.id, name="t")
            await session.commit()

            updated = await _STORE.update_fields(session, created.id, description="x")
            await session.commit()

            assert updated.updated_at is not None
            assert updated.created_at is not None

    async def test_two_concurrent_edits_do_not_lose_one(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The revision counts edits, so both of two racing edits must land.

        Bumping a revision means reading the old one first. Without the row
        lock both readers see version 1, both write 2, and the later write
        silently replaces the earlier one while both callers are told they
        succeeded — data loss with no error anywhere.
        """
        async with session_factory() as setup:
            owner = await _make_user(setup, "alice")
            created = await _make_template(setup, owner_id=owner.id, name="t")
            await setup.commit()
            template_id, owner_id = created.id, owner.id

        async def edit(content: str) -> None:
            async with session_factory() as session:
                await _STORE.update_fields(session, template_id, content=content)
                await session.commit()

        # Genuinely concurrent: two sessions, two connections, one row.
        await asyncio.gather(edit("room:\n  name: one\n"), edit("room:\n  name: two\n"))

        async with session_factory() as session:
            final = await _STORE.get(session, template_id)
            assert final is not None
            # Three, not two: each edit counted, neither overwrote the other's
            # bump. Which of the two documents won is up to the scheduler.
            assert final.version == 3
            assert final.content in (
                "room:\n  name: one\n",
                "room:\n  name: two\n",
            )
            assert final.owner_id == owner_id

    async def test_no_lost_update_when_the_row_was_already_read_unlocked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The router's real order: read to check ownership, then edit.

        That first read seeds the session's identity map, so the locked read
        inside `update_fields` has a stale copy sitting in front of it. If the
        lock does not displace that copy, the edit is computed from the value
        the loser read and the winner's write disappears — with the lock in
        place and both callers told they succeeded.
        """
        async with session_factory() as setup:
            owner = await _make_user(setup, "alice")
            created = await _make_template(setup, owner_id=owner.id, name="t")
            await setup.commit()
            template_id = created.id

        loser_has_read = asyncio.Event()
        winner_committed = asyncio.Event()

        async def winner() -> None:
            await loser_has_read.wait()
            async with session_factory() as session:
                await _STORE.get(session, template_id)
                await _STORE.update_fields(session, template_id, content="from-winner")
                await session.commit()
            winner_committed.set()

        async def loser() -> None:
            async with session_factory() as session:
                # Ownership check, unlocked — this is what seeds the stale copy.
                await _STORE.get(session, template_id)
                loser_has_read.set()
                await winner_committed.wait()
                await _STORE.update_fields(session, template_id, content="from-loser")
                await session.commit()

        await asyncio.gather(winner(), loser())

        async with session_factory() as session:
            final = await _STORE.get(session, template_id)
            assert final is not None
            assert final.version == 3, "an edit was computed from a stale read"
            assert final.content == "from-loser"

    async def test_update_of_a_missing_template_raises(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            with pytest.raises(ValueError, match="Template not found"):
                await _STORE.update_fields(session, "nope", description="x")


class TestTemplateStoreDelete:
    async def test_delete_removes_the_template(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _make_user(session, "alice")
            created = await _make_template(session, owner_id=owner.id, name="t")

            await _STORE.delete(session, created.id)
            assert await _STORE.get(session, created.id) is None
            assert (
                await _STORE.list_all(
                    session, viewer=Principal("", is_admin=True, is_operator=True)
                )
                == []
            )

    async def test_delete_of_a_missing_template_raises(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            with pytest.raises(ValueError, match="Template not found"):
                await _STORE.delete(session, "nope")


class TestGuard:
    async def test_a_guard_that_refuses_leaves_the_row_as_it_was(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A guard that raises leaves the content and the version as they were."""
        async with session_factory() as session:
            alice = await _make_user(session, "alice")
            created = await _make_template(
                session, owner_id=alice.id, name="t", content="a"
            )
            await session.commit()
            template_id = created.id

            def refuse(_row: Template) -> None:
                raise PermissionError("closed since")

            with pytest.raises(PermissionError):
                await _STORE.update_fields(
                    session, template_id, content="b", guard=refuse
                )
            await session.rollback()

        async with session_factory() as session:
            reloaded = await _STORE.get(session, template_id)
            assert reloaded is not None
            assert (reloaded.content, reloaded.version) == ("a", 1)
