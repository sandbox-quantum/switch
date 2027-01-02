"""What an operator links by hand when a server moves to the WorkOS
directory, against Postgres, on the restricted role row-level security
applies to; `owner` only arranges fixtures and reads results."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from switch_core.config import WORKOS_IDENTITY_ISSUER
from switch_core.db.audit import OrganizationAuditAction
from switch_core.db.models import (
    OidcIdentity,
    Organization,
    OrganizationAuditEvent,
    User,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.workos_authkit import AuthKitRefused
from switch_core.workos_linking import (
    LinkingError,
    check_from_issuer,
    label_legacy_identities,
    link_accounts,
    link_organization,
    record_user_ids,
)
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _applicable(customer: str | None = None) -> dict:
    """A WorkOS organization Switch may link, whose `external_id` is a tenant
    id equal to its `metadata.tenant_id`."""
    customer = customer or f"ten_{uuid.uuid4()}"
    return {"external_id": customer, "metadata": {"tenant_id": customer}}


class _WorkOS:
    """Answers the two reads linking makes: organizations by id, users by
    address."""

    def __init__(
        self,
        organizations: dict[str, dict] | None = None,
        users: dict[str, list[dict]] | None = None,
    ) -> None:
        self.organizations = organizations or {}
        self.users = users or {}

    async def organization(self, workos_organization_id: str) -> dict:
        return self.organizations[workos_organization_id]

    async def users_with_email(self, email: str) -> list[dict]:
        return self.users.get(email, [])

    async def user(self, user_id: str) -> dict | None:
        for listed in self.users.values():
            for user in listed:
                if user.get("id") == user_id:
                    return user
        return None


async def _organization(session_factory, workos_organization_id: str | None) -> str:
    organization_id = _id("org")
    async with session_factory() as session:
        session.add(
            Organization(
                id=organization_id,
                slug=organization_id,
                name="Acme",
                workos_organization_id=workos_organization_id,
            )
        )
        await session.commit()
    return organization_id


async def _person(session_factory) -> User:
    user_id = _id("user")
    user = User(id=user_id, name=user_id, email=f"{user_id}@example.test", role="user")
    async with session_factory() as session:
        session.add(user)
        await session.commit()
    return user


async def _identities(session_factory, user_id: str) -> list[tuple[str | None, str]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(OidcIdentity.iss, OidcIdentity.sub).where(
                OidcIdentity.user_id == user_id
            )
        )
        return [(iss, sub) for iss, sub in rows]


class TestLinkingAnOrganization:
    async def test_links_it_records_the_customer_and_audits_it(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        organization_id = await _organization(owner, None)
        workos_id, customer = _id("org_workos"), f"ten_{uuid.uuid4()}"
        workos = _WorkOS(organizations={workos_id: _applicable(customer)})

        said = await link_organization(
            restricted,
            workos,  # type: ignore[arg-type]
            organization_id,
            workos_id,
            replace=False,
        )

        assert "now follows" in said
        async with owner() as session:
            organization = await session.get(Organization, organization_id)
            [event] = await session.scalars(
                select(OrganizationAuditEvent).where(
                    OrganizationAuditEvent.organization_id == organization_id,
                    OrganizationAuditEvent.action
                    == OrganizationAuditAction.LINKED_TO_DIRECTORY,
                )
            )
        assert organization is not None
        assert organization.workos_organization_id == workos_id
        assert organization.customer_id == customer
        assert event.details == {
            "workos_organization_id": workos_id,
            "customer_id": customer,
        }

    async def test_linking_it_again_to_the_same_one_changes_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        workos_id = _id("org_workos")
        organization_id = await _organization(rls_harness.owner, workos_id)

        said = await link_organization(
            rls_harness.restricted,
            _WorkOS(organizations={workos_id: _applicable()}),  # type: ignore[arg-type]
            organization_id,
            workos_id,
            replace=False,
        )

        assert "already follows" in said

    async def test_an_organization_linked_elsewhere_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        organization_id = await _organization(rls_harness.owner, _id("org_workos"))
        other = _id("org_workos")

        with pytest.raises(LinkingError, match="already follows"):
            await link_organization(
                rls_harness.restricted,
                _WorkOS(organizations={other: _applicable()}),  # type: ignore[arg-type]
                organization_id,
                other,
                replace=False,
            )

    async def test_a_workos_organization_another_follows_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        workos_id = _id("org_workos")
        await _organization(rls_harness.owner, workos_id)
        organization_id = await _organization(rls_harness.owner, None)

        with pytest.raises(LinkingError, match="Another organization"):
            await link_organization(
                rls_harness.restricted,
                _WorkOS(organizations={workos_id: _applicable()}),  # type: ignore[arg-type]
                organization_id,
                workos_id,
                replace=False,
            )

    async def test_an_unknown_organization_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        workos_id = _id("org_workos")

        with pytest.raises(LinkingError, match="No organization"):
            await link_organization(
                rls_harness.restricted,
                _WorkOS(organizations={workos_id: _applicable()}),  # type: ignore[arg-type]
                _id("org"),
                workos_id,
                replace=False,
            )

    @pytest.mark.parametrize(
        "workos_organization",
        [
            {},
            {"metadata": {"tenant_id": "ten_00000000-0000-0000-0000-000000000001"}},
            {
                "external_id": "ten_00000000-0000-0000-0000-000000000001",
                "metadata": {"tenant_id": "ten_00000000-0000-0000-0000-000000000002"},
            },
        ],
        ids=["no_customer", "no_external_id", "mismatch"],
    )
    async def test_a_workos_organization_that_is_not_applicable_is_refused(
        self, rls_harness: RLSHarness, workos_organization: dict
    ) -> None:
        workos_id = _id("org_workos")
        organization_id = await _organization(rls_harness.owner, None)

        with pytest.raises(LinkingError, match="can't be linked") as refused:
            await link_organization(
                rls_harness.restricted,
                _WorkOS(organizations={workos_id: workos_organization}),  # type: ignore[arg-type]
                organization_id,
                workos_id,
                replace=False,
            )

        assert workos_id in str(refused.value)
        async with rls_harness.owner() as session:
            organization = await session.get(Organization, organization_id)
        assert organization is not None
        assert organization.workos_organization_id is None


class TestLinkingAccounts:
    async def test_reports_without_writing_then_links_with_apply(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        issuer = f"https://{_id('auth')}.example.test"
        ada = await _person(owner)
        workos = _WorkOS(
            users={
                ada.email: [
                    {"id": "user_ADA", "email": ada.email, "email_verified": True}
                ]
            }
        )

        reported = await link_accounts(
            restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            issuer,
            from_issuer=None,
            apply=False,
        )
        [mine] = [link for link in reported if link.user_id == ada.id]
        assert mine.outcome == "would link WorkOS user user_ADA"
        assert await _identities(owner, ada.id) == []

        applied = await link_accounts(
            restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            issuer,
            from_issuer=None,
            apply=True,
        )
        [mine] = [link for link in applied if link.user_id == ada.id]
        assert mine.linked
        assert await _identities(owner, ada.id) == [(issuer, "user_ADA")]
        # WorkOS asserted the account's own address verified.
        async with owner() as session:
            linked = await session.get(User, ada.id)
        assert linked is not None and linked.email_verified_at is not None

        again = await link_accounts(
            restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            issuer,
            from_issuer=None,
            apply=True,
        )
        assert ada.id not in {link.user_id for link in again}

    @pytest.mark.parametrize(
        ("workos_users", "outcome"),
        [
            ([], "no WorkOS user has this address"),
            (
                [
                    {"id": "user_A", "email_verified": True},
                    {"id": "user_B", "email_verified": True},
                ],
                "2 WorkOS users have this address",
            ),
            (
                [{"id": "user_A", "email_verified": False}],
                "WorkOS user user_A has not verified this address",
            ),
        ],
    )
    async def test_an_account_without_one_verified_match_is_left(
        self, rls_harness: RLSHarness, workos_users: list[dict], outcome: str
    ) -> None:
        owner = rls_harness.owner
        issuer = f"https://{_id('auth')}.example.test"
        ada = await _person(owner)
        workos = _WorkOS(
            users={ada.email: [{**user, "email": ada.email} for user in workos_users]}
        )

        links = await link_accounts(
            rls_harness.restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            issuer,
            from_issuer=None,
            apply=True,
        )

        [mine] = [link for link in links if link.user_id == ada.id]
        assert mine.outcome == outcome
        assert not mine.linked
        assert await _identities(owner, ada.id) == []

    async def test_a_workos_user_linked_to_another_account_is_left(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        issuer = f"https://{_id('auth')}.example.test"
        ada, bea = await _person(owner), await _person(owner)
        async with owner() as session:
            session.add(OidcIdentity(user_id=bea.id, iss=issuer, sub="user_ADA"))
            await session.commit()
        workos = _WorkOS(
            users={
                ada.email: [
                    {"id": "user_ADA", "email": ada.email, "email_verified": True}
                ]
            }
        )

        links = await link_accounts(
            rls_harness.restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            issuer,
            from_issuer=None,
            apply=True,
        )

        [mine] = [link for link in links if link.user_id == ada.id]
        assert mine.outcome == f"WorkOS user user_ADA is linked to account {bea.id}"
        assert await _identities(owner, ada.id) == []


class TestMovingFromOneSignInToAnother:
    async def test_an_account_is_linked_to_the_same_workos_user_its_identity_copied(
        self, rls_harness: RLSHarness
    ) -> None:
        """WorkOS user ids are the same in every application of an environment,
        so a Connect sign-in's subject is the AuthKit one. Copied, so signing
        in the old way still works if the move is undone."""
        owner = rls_harness.owner
        connect = f"https://{_id('authkit')}.example.test"
        ada = await _person(owner)
        async with owner() as session:
            session.add(OidcIdentity(user_id=ada.id, iss=connect, sub="user_ADA"))
            await session.commit()
        workos = _WorkOS(
            users={
                "someone-else@example.test": [
                    {
                        "id": "user_ADA",
                        "email": "ada.new@example.test",
                        "email_verified": True,
                    }
                ]
            }
        )

        links = await link_accounts(
            rls_harness.restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            WORKOS_IDENTITY_ISSUER,
            from_issuer=connect,
            apply=True,
        )

        [mine] = [link for link in links if link.user_id == ada.id]
        assert mine.linked
        assert mine.outcome == (
            "linked WorkOS user user_ADA (as before); WorkOS has its address as "
            "'ada.new@example.test'"
        )
        assert sorted(await _identities(owner, ada.id)) == sorted(
            [(connect, "user_ADA"), (WORKOS_IDENTITY_ISSUER, "user_ADA")]
        )

    async def test_an_earlier_user_this_environment_lacks_is_linked_by_address(
        self, rls_harness: RLSHarness
    ) -> None:
        """Moving to another environment: the old ids mean nothing there."""
        owner = rls_harness.owner
        old = f"https://{_id('authkit')}.example.test"
        ada = await _person(owner)
        async with owner() as session:
            session.add(OidcIdentity(user_id=ada.id, iss=old, sub="user_IN_OLD_ENV"))
            await session.commit()
        workos = _WorkOS(
            users={
                ada.email: [
                    {"id": "user_NEW_ENV", "email": ada.email, "email_verified": True}
                ]
            }
        )

        links = await link_accounts(
            rls_harness.restricted,
            workos,  # type: ignore[arg-type]
            UserStore(),
            WORKOS_IDENTITY_ISSUER,
            from_issuer=old,
            apply=True,
        )

        [mine] = [link for link in links if link.user_id == ada.id]
        assert mine.outcome == "linked WorkOS user user_NEW_ENV"
        assert (WORKOS_IDENTITY_ISSUER, "user_NEW_ENV") in await _identities(
            owner, ada.id
        )

    async def test_identities_from_before_issuers_were_tracked_are_labelled_first(
        self, rls_harness: RLSHarness
    ) -> None:
        owner = rls_harness.owner
        connect = f"https://{_id('authkit')}.example.test"
        ada = await _person(owner)
        async with owner() as session:
            session.add(OidcIdentity(user_id=ada.id, iss=None, sub=f"user_{ada.id}"))
            await session.commit()

        assert await label_legacy_identities(owner, connect, apply=False) >= 1
        assert await _identities(owner, ada.id) == [(None, f"user_{ada.id}")]
        assert await label_legacy_identities(owner, connect, apply=True) >= 1
        assert await _identities(owner, ada.id) == [(connect, f"user_{ada.id}")]

    async def test_an_issuer_no_account_signs_in_under_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        """A misspelt issuer (here a trailing slash) would label the legacy
        identities with a name the old sign-in never matches again."""
        owner = rls_harness.owner
        connect = f"https://{_id('authkit')}.example.test"
        ada = await _person(owner)
        legacy = await _person(owner)
        async with owner() as session:
            session.add(OidcIdentity(user_id=ada.id, iss=connect, sub="user_ADA"))
            session.add(OidcIdentity(user_id=legacy.id, iss=None, sub="user_OLD"))
            await session.commit()

        with pytest.raises(LinkingError) as refused:
            await check_from_issuer(
                rls_harness.restricted, WORKOS_IDENTITY_ISSUER, connect + "/"
            )
        assert f"--from-issuer '{connect}/' is not an issuer" in str(refused.value)
        assert repr(connect) in str(refused.value)
        assert await _identities(owner, legacy.id) == [(None, "user_OLD")]

        await check_from_issuer(rls_harness.restricted, WORKOS_IDENTITY_ISSUER, connect)

    async def test_the_issuer_signed_in_under_now_is_refused(
        self, rls_harness: RLSHarness
    ) -> None:
        with pytest.raises(LinkingError, match="signs in under already"):
            await check_from_issuer(
                rls_harness.restricted, WORKOS_IDENTITY_ISSUER, WORKOS_IDENTITY_ISSUER
            )


class _UserUpdates:
    """Stands in for updating a WorkOS user: keeps what was written, or
    refuses with `status`."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.written: list[tuple[str, str]] = []

    async def record_switch_user_id(
        self, workos_user_id: str, switch_user_id: str
    ) -> None:
        if self.status != 200:
            raise AuthKitRefused("refused", self.status, None, {})
        self.written.append((workos_user_id, switch_user_id))


async def _signs_in_as(session_factory, user: User, issuer: str, sub: str) -> None:
    async with session_factory() as session:
        session.add(OidcIdentity(user_id=user.id, iss=issuer, sub=sub))
        await session.commit()


class TestWritingUserIdsOntoWorkOSUsers:
    async def test_reports_without_writing_then_writes_with_apply(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        issuer = f"https://{_id('auth')}.example.test"
        ada, grace, alan, mary = [await _person(owner) for _ in range(4)]
        subs = {person.id: _id("user_workos") for person in (ada, grace, alan, mary)}
        for person in (ada, grace, alan, mary):
            await _signs_in_as(owner, person, issuer, subs[person.id])
        workos = _WorkOS(
            users={
                "ada": [{"id": subs[ada.id]}],
                "grace": [
                    {"id": subs[grace.id], "metadata": {"switch_user_id": grace.id}}
                ],
                "alan": [
                    {"id": subs[alan.id], "metadata": {"switch_user_id": "another"}}
                ],
            }
        )
        updates = _UserUpdates()

        reported = await record_user_ids(
            restricted,
            workos,  # type: ignore[arg-type]
            updates,  # type: ignore[arg-type]
            issuer,
            apply=False,
        )
        assert {record.user_id: record.outcome for record in reported} == {
            ada.id: "would write it",
            grace.id: "already carries it",
            alan.id: "would write it in place of another",
            mary.id: "this WorkOS environment has no such user",
        }
        assert updates.written == []

        applied = await record_user_ids(
            restricted,
            workos,  # type: ignore[arg-type]
            updates,  # type: ignore[arg-type]
            issuer,
            apply=True,
        )
        assert {record.user_id for record in applied if record.written} == {
            ada.id,
            alan.id,
        }
        assert sorted(updates.written) == sorted(
            [(subs[ada.id], ada.id), (subs[alan.id], alan.id)]
        )

    async def test_identities_from_another_issuer_are_left(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        issuer = f"https://{_id('auth')}.example.test"
        ada = await _person(owner)
        await _signs_in_as(owner, ada, f"{issuer}/other", "user_ADA")
        updates = _UserUpdates()
        assert (
            await record_user_ids(
                restricted,
                _WorkOS(users={"ada": [{"id": "user_ADA"}]}),  # type: ignore[arg-type]
                updates,  # type: ignore[arg-type]
                issuer,
                apply=True,
            )
            == []
        )
        assert updates.written == []

    async def test_a_key_that_may_not_update_users_stops_the_run(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        issuer = f"https://{_id('auth')}.example.test"
        ada = await _person(owner)
        await _signs_in_as(owner, ada, issuer, "user_ADA")
        with pytest.raises(LinkingError, match="permission to update users"):
            await record_user_ids(
                restricted,
                _WorkOS(users={"ada": [{"id": "user_ADA"}]}),  # type: ignore[arg-type]
                _UserUpdates(status=403),  # type: ignore[arg-type]
                issuer,
                apply=True,
            )

    async def test_a_user_workos_will_not_update_is_reported_and_the_run_goes_on(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        issuer = f"https://{_id('auth')}.example.test"
        ada = await _person(owner)
        await _signs_in_as(owner, ada, issuer, "user_ADA")
        [record] = await record_user_ids(
            restricted,
            _WorkOS(users={"ada": [{"id": "user_ADA"}]}),  # type: ignore[arg-type]
            _UserUpdates(status=422),  # type: ignore[arg-type]
            issuer,
            apply=True,
        )
        assert (record.written, record.outcome) == (False, "not written: refused")


class TestReplacingAnOrganizationsLink:
    async def test_replace_follows_the_new_one_and_records_the_old(
        self, rls_harness: RLSHarness
    ) -> None:
        owner, restricted = rls_harness.owner, rls_harness.restricted
        old, new = _id("org_old"), _id("org_new")
        organization_id = await _organization(owner, old)
        workos = _WorkOS(organizations={new: _applicable()})

        said = await link_organization(
            restricted,
            workos,  # type: ignore[arg-type]
            organization_id,
            new,
            replace=True,
        )

        assert f"in place of {old}" in said
        async with owner() as session:
            organization = await session.get(Organization, organization_id)
            events = list(
                await session.scalars(
                    select(OrganizationAuditEvent).where(
                        OrganizationAuditEvent.organization_id == organization_id
                    )
                )
            )
        assert organization is not None and organization.workos_organization_id == new
        assert events[-1].details["replaced_workos_organization_id"] == old  # type: ignore[index]
