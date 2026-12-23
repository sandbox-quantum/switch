from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.accounts.service_account import sign_in_refusal
from switch_core.authz import (
    ORGANIZATION_ADMIN_ROLE,
    TENANT_ADMIN_ROLES,
    administers_tenant,
    effective_tenant_role,
)
from switch_core.db.models import (
    OidcIdentity,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.tenant_context import current_tenant_id

logger = logging.getLogger(__name__)

# One retry: after a unique-constraint conflict, the row the other transaction
# just committed is visible to the retry's lookups, so a second collision
# would mean something other than the race this exists for.
_MAX_ATTEMPTS = 2

_LAST_TENANT_KEY = "last_tenant_id"

_ORGANIZATIONS_LEFT_KEY = "organizations_left"

# Postgres's default name for `users.email`'s unique constraint, from the
# migration that created the table.
_EMAIL_CONSTRAINT = "users_email_key"


def email_taken(err: IntegrityError) -> bool:
    """Whether `err` is another account already holding the email, rather than
    any other integrity failure, which is a bug to let propagate and not a
    conflict to report."""
    # asyncpg's own exception, which carries the constraint name, is the
    # cause of the DBAPI adapter's.
    cause = getattr(err.orig, "__cause__", None)
    return getattr(cause, "constraint_name", None) == _EMAIL_CONSTRAINT


class OidcUser(NamedTuple):
    """The account an OIDC identity resolved to, and whether resolving it
    made the account (a first sign-in) rather than finding or linking one."""

    user: User
    created: bool


class OidcIdentityConflictError(Exception):
    """An unverified OIDC login's email already belongs to a different account,
    or the account it would link to is one nobody signs in as
    (`service_account.sign_in_refusal`).

    Raised instead of silently linking the IdP identity to a pre-existing
    account: an unverified email is attacker-controllable, so trusting it to
    pick an account is an account-takeover vector. A verified email links
    instead — see ``get_or_create_oidc_user``.

    A rejected security decision, not a retry-able condition — distinct from
    ``OidcIdentityRaceError``, so an operator watching for the latter is not
    drowned in the former (or vice versa).
    """


class UnconfirmedAccountLinkError(OidcIdentityConflictError):
    """A verified sign-in's address belongs to an account that already has a
    sign-in credential (a password or linked identity) and has never confirmed
    that address, so the sign-in is not linked to it: whoever made that account
    need not own the address. The person confirms it by signing in to that
    account, or an operator does (`switch-accounts verify-email`)."""


class OidcIdentityRaceError(Exception):
    """Two logins raced to provision or link the same identity or email twice
    in a row.

    Transient contention, not a security decision: the caller should retry
    the login rather than treat this as an attack signal. Kept separate from
    ``OidcIdentityConflictError`` so the two can be told apart in logs and
    given different HTTP treatment at the callback.
    """


class SignupRefusedError(Exception):
    """An OIDC sign-in would have created a new account, and the caller said
    new accounts may not be created for this request. Existing accounts are
    still found and linked; only provisioning a new one is refused."""


class UserStore:
    async def create(self, session: AsyncSession, user: User) -> None:
        """Create the user, and a membership in the tenant bound to the
        caller's context: self sign-up, JIT OIDC provisioning into the default
        workspace, the agent-registration service account and startup admin
        seeding, each of which places the account somewhere on purpose.

        An account the platform operator adds is placed nowhere
        (`create_without_membership`).
        """
        session.add(user)
        await session.flush()
        await self.ensure_membership(session, user)

    async def create_without_membership(
        self, session: AsyncSession, user: User
    ) -> None:
        """Create the user in no workspace and no organization, as the
        platform operator adding an account from Platform › Users does.

        The account signs in to onboarding (`describe_session_state`'s
        `needs_workspace`) until an invitation, a domain join or an
        organization admin puts it in a workspace. Its global role is the
        server's, not any organization's, so an operator made this way holds
        no workspace or organization role either.
        """
        session.add(user)
        await session.flush()

    async def ensure_membership(self, session: AsyncSession, user: User) -> bool:
        """Give `user` a membership if they have none; leave any they have.

        Returns whether one was written, so a repair path can say it repaired
        something instead of logging on every boot.

        Called from every path that can produce, or inherit, a user who would
        otherwise have zero: creation, linking an identity to an account that
        predates memberships existing, and the startup admin seeding
        (`main.py`), which reaches accounts none of the others do. Idempotent
        because most of those run against accounts that already have one, and
        adding a second would be worse than adding none — resolution refuses
        to pick between two.

        Public for the sake of that last caller. An account with no membership
        cannot sign in at all (`gateway/auth.py` answers 403), and until this
        was reachable from seeding, the only thing that ever repaired one was
        an OIDC login — so a password-only account in that state had no remedy
        inside the product and needed direct SQL.

        Joins the tenant bound to the caller's context. There is no fallback: `tenant_id`
        is not nullable and nothing else in this schema fills it in, so an
        unbound caller would otherwise get whichever tenant this function
        happened to name — the same silent write into a real tenant that
        `require_tenant_id` exists to refuse, and this is the one scoped write
        the model default cannot cover because `TenantMember` is addressed by
        its whole primary key. The seeding paths that legitimately run with
        nothing bound name tenant zero themselves (`main.py`,
        `gateway/oidc_routes.py`).

        The role mirrors the migration's own mapping for pre-existing users:
        `admin` for the global admin role, `member` otherwise. That reaches an
        operator only through startup seeding, which makes the configured
        administrator account the default workspace's admin; an operator the
        platform operator adds is created with no membership, and linking an
        identity joins as a member (`_link_identity`).
        """
        return await self._ensure_membership(
            session, user, "admin" if user.role == "admin" else "member"
        )

    async def _ensure_membership(
        self, session: AsyncSession, user: User, role: str
    ) -> bool:
        existing = await session.execute(
            select(TenantMember.tenant_id).where(TenantMember.user_id == user.id)
        )
        if existing.first() is not None:
            return False
        tenant_id = require_tenant_id()
        session.add(TenantMember(tenant_id=tenant_id, user_id=user.id, role=role))
        await session.flush()
        await self._join_organization(
            session,
            tenant_id=tenant_id,
            user_id=user.id,
            role="org_admin" if role == "admin" else "member",
        )
        return True

    async def get(self, session: AsyncSession, user_id: str) -> User | None:
        return await session.get(User, user_id)

    async def names_by_id(
        self, session: AsyncSession, user_ids: Collection[str]
    ) -> dict[str, str]:
        """Each existing user's name, keyed by id, in one query.

        For the lists that show an owner beside every row: one read for all
        the owners rather than one per owner. `users` carries no tenant, so
        what scopes this is the ids, which the caller took from rows its own
        tenant can see.
        """
        if not user_ids:
            return {}
        result = await session.execute(
            select(User.id, User.name).where(User.id.in_(user_ids))
        )
        return {user_id: name for user_id, name in result.all()}

    async def exists(self, session: AsyncSession, user_id: str) -> bool:
        """Whether this id names a real account, without loading the row.

        Tenant resolution needs the answer on a session it closes immediately
        (`gateway/auth.py`), and a `User` loaded there would be attached to a
        session nobody can commit — the exact shape of bug this replaced. It
        needs no attribute of the row, only that there is one.
        """
        result = await session.execute(select(User.id).where(User.id == user_id))
        return result.first() is not None

    async def session_version(self, session: AsyncSession, user_id: str) -> int | None:
        """The account's current session version, or None if there is no
        such account. Read without loading the row, for the reason `exists`
        gives."""
        result = await session.execute(
            select(User.session_version).where(User.id == user_id)
        )
        version: int | None = result.scalar_one_or_none()
        return version

    async def end_sessions(self, session: AsyncSession, user_id: str) -> None:
        """Invalidate every session cookie the account holds by moving its
        session version on. Lands when the caller commits."""
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(session_version=User.session_version + 1)
        )

    async def created_in_last_hour(self, session: AsyncSession) -> tuple[int, int]:
        """Users created in the last hour, and whole seconds until the oldest
        of them leaves that window (0 when there are none).

        Measured on the database clock so every replica sees the same window.
        """
        window = timedelta(hours=1)
        remaining = func.ceil(
            func.extract("epoch", func.min(User.created_at) + window - func.now())
        )
        row = (
            await session.execute(
                select(
                    func.count(),
                    case((func.count() == 0, 0), else_=func.greatest(remaining, 1)),
                ).where(User.created_at > func.now() - window)
            )
        ).one()
        return int(row[0]), int(row[1])

    async def get_by_email(self, session: AsyncSession, email: str) -> User | None:
        """Case-insensitive: an IdP and a person typing a password don't
        reliably agree on the casing of the same mailbox, and accounts must
        be the same account regardless. Backed by ``ix_users_email_lower``.

        ``users.email`` is still case-sensitively unique, so two rows
        differing only in case can already exist from before this method
        compared case-insensitively. A login must not turn that into a 500;
        neither should it silently guess between two real accounts — one of
        which could be an admin — since a random pick that happens to change
        between calls is a worse failure mode than a wrong-but-stable one, and
        a wrong one nobody hears about is worse than either. So the pick is
        made deterministic — ordered by ``id``, which is an arbitrary but
        stable tiebreak, not a claim that the lower id is the "real" or
        original account — and the ambiguity itself is logged loudly so it
        gets noticed and cleaned up rather than repeating unnoticed on every
        login.
        """
        result = await session.execute(
            select(User)
            .where(func.lower(User.email) == email.lower())
            .order_by(User.id)
        )
        users = result.scalars().all()
        if len(users) > 1:
            logger.error(
                "Multiple users share an email address case-insensitively "
                "(ids: %s); returning %s (lowest id, an arbitrary but stable "
                "pick). This is pre-existing duplicate data, not something "
                "this login caused — merge or rename the extra account(s).",
                [u.id for u in users],
                users[0].id,
            )
        return users[0] if users else None

    async def get_by_oidc_identity(
        self, session: AsyncSession, *, iss: str, sub: str, match_legacy: bool
    ) -> User | None:
        """Find the user linked to this IdP identity by its immutable (iss, sub).

        With `match_legacy`, a row with no stored issuer, from before issuers
        were tracked at all, matches on ``sub`` alone and has its issuer
        backfilled here, same as this identity did before it had its own
        table. ``ix_oidc_identities_sub_null_iss`` guarantees at most one such
        row per ``sub``, so this is a well-defined lookup and not a guess
        between rows. Without it such a row is left alone: a sign-in through
        WorkOS AuthKit must not move a row the previous sign-in made, which
        `switch-link-workos accounts` copies instead.
        """
        result = await session.execute(
            select(User)
            .join(OidcIdentity, OidcIdentity.user_id == User.id)
            .where(OidcIdentity.iss == iss, OidcIdentity.sub == sub)
        )
        user = result.scalar_one_or_none()
        if user is not None or not match_legacy:
            return user

        legacy = await session.execute(
            select(OidcIdentity).where(
                OidcIdentity.iss.is_(None), OidcIdentity.sub == sub
            )
        )
        identity = legacy.scalar_one_or_none()
        if identity is None:
            return None
        identity.iss = iss
        await session.flush()
        return await session.get(User, identity.user_id)

    async def oidc_subject(
        self, session: AsyncSession, user_id: str, iss: str
    ) -> str | None:
        """The `sub` `user_id` signs in as at issuer `iss`, or None if they
        have no identity there."""
        subject: str | None = await session.scalar(
            select(OidcIdentity.sub).where(
                OidcIdentity.user_id == user_id, OidcIdentity.iss == iss
            )
        )
        return subject

    async def _has_oidc_identity(self, session: AsyncSession, user_id: str) -> bool:
        result = await session.execute(
            select(OidcIdentity.id).where(OidcIdentity.user_id == user_id).limit(1)
        )
        return result.first() is not None

    async def get_or_create_oidc_user(
        self,
        session: AsyncSession,
        *,
        iss: str,
        email: str,
        name: str,
        sub: str,
        email_verified: bool,
        join_tenant: bool,
        link_by_email: bool,
        create_allowed: bool,
        match_legacy: bool,
    ) -> OidcUser:
        """Resolve an OIDC identity to a gateway user, provisioning on first
        login (JIT). `created` says whether this call made the account.

        `link_by_email` false refuses to link a new identity to an existing
        account by email at all, verified or not: where the identity provider
        is shared with other products (the WorkOS directory), its subject is
        the only link, and an existing account is linked to it by an
        administrator, never by a matching address.

        `join_tenant` decides whether an account this creates, or links, is
        given a membership in the tenant bound to the caller's context. With
        it false, the account is left with none: that is how a deployment with
        self-service sign-up hands a newcomer to onboarding — create a
        workspace or accept an invitation — instead of placing them somewhere
        on its own (`gateway_signup_mode`).

        Accounts are keyed on verified email, not on login method: a subject
        already linked to a user is returned as-is (looked up on the
        immutable ``(iss, sub)`` pair, never the mutable email). Otherwise, a
        *verified* email that matches an existing account links this identity
        to it — one user can hold several linked identities — so someone who
        signed up with a password and later signs in with an IdP sharing that
        email lands in the same account instead of a second one.

        An unverified email must never pick an *existing, different* account:
        that is an attacker-controllable claim, so a collision is refused
        rather than linked. A brand-new email — verified or not — provisions
        a fresh ``user`` (no password hash), stored lower-cased so accounts
        this method creates don't add new case variants of their own; this
        does not touch the casing of any pre-existing row. This guarantee
        does not extend to a legacy identity already linked before issuers
        were tracked (see ``get_by_oidc_identity``): that keeps resolving,
        and backfilling its issuer, purely by matching ``sub`` — without
        consulting email, ``email_verified``, or even the issuer on the
        incoming claim — exactly as it did before this identity had its own
        table.

        Nor may a verified email link into an existing account that already has
        a password or linked identity and whose own address was never confirmed
        (`users.email_verified_at`): whoever made that account may not own
        the address, and linking would let them into the account its owner
        then signs in to. The account confirms its address first.

        An identity whose email is verified, and is the account's own
        address, confirms the account's address
        (``record_email_verified``).

        ``match_legacy`` is ``get_by_oidc_identity``'s.

        ``create_allowed`` false refuses to provision a new account, with
        ``SignupRefusedError``, and changes nothing else: a known identity is
        still returned and a verified email still linked.

        Two logins racing to provision or link the same identity or the same
        new email hit a unique-constraint conflict inside a savepoint rather
        than either one silently overwriting the other or losing the rest of
        the caller's transaction; this retries once against whichever row
        won, so the raced request resolves to that row instead of a 500.
        """
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            user = await self.get_by_oidc_identity(
                session, iss=iss, sub=sub, match_legacy=match_legacy
            )
            if user is not None:
                if email_verified:
                    await self.record_email_verified(session, user, email)
                return OidcUser(user, created=False)

            existing = await self.get_by_email(session, email)
            if existing is not None:
                if not link_by_email:
                    raise OidcIdentityConflictError(
                        f"An account with email {email!r} already exists here, "
                        "and this sign-in is not linked to it. Ask your "
                        "administrator to link it."
                    )
                if not email_verified:
                    raise OidcIdentityConflictError(
                        f"An account with email {email!r} already exists and "
                        "this identity's email is not verified."
                    )
                if existing.email_verified_at is None and (
                    existing.password_hash is not None
                    or await self._has_oidc_identity(session, existing.id)
                ):
                    raise UnconfirmedAccountLinkError(
                        f"An account with email {email!r} already exists, has a "
                        "password or linked identity, and has never confirmed "
                        "that address, so this sign-in is not linked to it. "
                        "Sign in as that account and confirm the address first, "
                        "or ask your administrator."
                    )
                try:
                    async with session.begin_nested():
                        await self._link_identity(
                            session,
                            user=existing,
                            iss=iss,
                            sub=sub,
                            join_tenant=join_tenant,
                        )
                except IntegrityError:
                    self._raise_if_exhausted(attempt)
                    continue
                await self.record_email_verified(session, existing, email)
                return OidcUser(existing, created=False)

            if not create_allowed:
                raise SignupRefusedError(
                    "A new account may not be created for this sign-in"
                )
            user = User(
                name=name,
                email=email.lower(),
                role="user",
                password_hash=None,
                email_verified_at=datetime.now(UTC) if email_verified else None,
            )
            try:
                async with session.begin_nested():
                    if join_tenant:
                        await self.create(session, user)
                    else:
                        session.add(user)
                        await session.flush()
                    await self._link_identity(
                        session,
                        user=user,
                        iss=iss,
                        sub=sub,
                        join_tenant=join_tenant,
                    )
            except IntegrityError:
                self._raise_if_exhausted(attempt)
                continue
            return OidcUser(user, created=True)

        raise AssertionError("unreachable: the loop above always returns or raises")

    async def record_email_verified(
        self, session: AsyncSession, user: User, proven: str
    ) -> None:
        """Record that `user` proved they receive mail at `proven`, if that
        is the account's own address (in any case); an address that is not
        the account's proves nothing about it, and changes nothing. Ends any
        confirmation link still out. Lands when the caller commits."""
        if proven.lower() != user.email.lower():
            return
        if (
            user.email_verified_at is not None
            and user.email_confirmation_sent_at is None
        ):
            return
        user.email_verified_at = user.email_verified_at or datetime.now(UTC)
        user.email_confirmation_sent_at = None
        await session.flush()
        logger.info("Email address of user %s is confirmed", user.id)

    def _raise_if_exhausted(self, attempt: int) -> None:
        # The savepoint above already rolled back just the failed write, not
        # the caller's whole transaction, so nothing to undo here.
        if attempt == _MAX_ATTEMPTS:
            raise OidcIdentityRaceError(
                "OIDC identity resolution raced twice in a row; refusing to "
                "guess a winner a third time."
            )

    async def link_oidc_identity(
        self, session: AsyncSession, *, user: User, iss: str, sub: str
    ) -> None:
        """Link `(iss, sub)` to `user`, as an operator does for an account that
        signed in some other way before (`workos_linking.py`)."""
        await self._link_identity(
            session, user=user, iss=iss, sub=sub, join_tenant=False
        )

    async def _link_identity(
        self,
        session: AsyncSession,
        *,
        user: User,
        iss: str,
        sub: str,
        join_tenant: bool,
    ) -> None:
        refusal = sign_in_refusal(user)
        if refusal is not None:
            raise OidcIdentityConflictError(refusal)
        session.add(OidcIdentity(user_id=user.id, iss=iss, sub=sub))
        await session.flush()
        # The most security-relevant event this store performs: it decides
        # which account an external identity provider can now sign in as.
        # Logged only after the flush succeeds, so a racer that loses to a
        # concurrent write (see get_or_create_oidc_user) never logs a link
        # that didn't happen.
        logger.warning(
            "Linking OIDC identity (iss=%r, sub=%r) to user %s", iss, sub, user.id
        )
        # Linking reaches accounts this store did not create, including any
        # that predate memberships — and an account with none can never sign
        # in again. The startup admin seeding repairs the deployment's own
        # admin; this repairs anyone else who signs in through an IdP. Under
        # self-service sign-up an account with none is not stranded — it is
        # sent to onboarding — so there is nothing to repair. A member, even
        # for an operator: the server's role grants no workspace's.
        if join_tenant:
            await self._ensure_membership(session, user, "member")

    async def remember_organization_left(
        self, session: AsyncSession, user_id: str, organization_id: str
    ) -> None:
        """Note that `user_id` was taken out of a workspace of
        `organization_id`, which may have been their last there: the
        organizations someone may be left in with no workspace, for them to
        be offered leaving (`organizations_left`). `users` is global, so any
        session writes it; lands when the caller commits."""
        user = await session.get(User, user_id)
        if user is None:
            raise RuntimeError(f"User {user_id} has no row to note an organization on")
        left = self.organizations_left(user)
        if organization_id in left:
            return
        user.metadata_ = {
            **(user.metadata_ or {}),
            _ORGANIZATIONS_LEFT_KEY: sorted([*left, organization_id]),
        }
        await session.flush()

    def organizations_left(self, user: User) -> list[str]:
        """The organizations `remember_organization_left` noted for `user`.

        Only a hint, as `last_tenant_id` is: whoever reads it checks each
        against the person's memberships as they stand.
        """
        value = (user.metadata_ or {}).get(_ORGANIZATIONS_LEFT_KEY)
        return (
            [v for v in value if isinstance(v, str)] if isinstance(value, list) else []
        )

    async def forget_organization_left(
        self, session: AsyncSession, user: User, organization_id: str
    ) -> None:
        """Drop `organization_id` from `organizations_left`, once they have
        left it. Lands when the caller commits."""
        left = self.organizations_left(user)
        if organization_id not in left:
            return
        user.metadata_ = {
            **(user.metadata_ or {}),
            _ORGANIZATIONS_LEFT_KEY: [o for o in left if o != organization_id],
        }
        await session.flush()

    def last_tenant_id(self, user: User) -> str | None:
        """The workspace `user` last selected, as recorded by
        `record_last_tenant`, or None if they never have.

        Only a preference: it names a tenant, it does not grant one. Whoever
        reads it must check it against the user's current memberships, since
        they may have been removed since it was written.
        """
        metadata = user.metadata_ or {}
        value = metadata.get(_LAST_TENANT_KEY)
        return value if isinstance(value, str) else None

    async def record_last_tenant(
        self, session: AsyncSession, user: User, tenant_id: str
    ) -> None:
        """Remember `tenant_id` as the workspace `user` last selected, so the
        next sign-in lands there rather than asking again."""
        user.metadata_ = {**(user.metadata_ or {}), _LAST_TENANT_KEY: tenant_id}
        await session.flush()

    async def record_team_survey(
        self, session: AsyncSession, user: User, answers: dict[str, Any]
    ) -> None:
        """Keep `user`'s answers to "Tell us about your team", replacing any
        given before. The caller has checked them against the choices."""
        user.team_survey = answers
        user.team_survey_answered_at = datetime.now(UTC)
        await session.flush()

    async def record_created_directory_organization(
        self, session: AsyncSession, user: User, workos_organization_id: str
    ) -> None:
        """Keep `workos_organization_id` as the directory organization `user`
        created (`User.created_directory_organization_id`)."""
        user.created_directory_organization_id = workos_organization_id
        await session.flush()

    async def record_license_acceptance(
        self, session: AsyncSession, user: User, version: str
    ) -> None:
        """Record that `user` accepted the license whose version is `version`, now."""
        user.license_accepted_version = version
        user.license_accepted_at = datetime.now(UTC)
        await session.flush()

    async def record_free_beta_seen(self, session: AsyncSession, user: User) -> None:
        """Record that `user` has seen the Free Beta dialog, now, unless they
        had before: the first time is kept, however often it is asked."""
        await session.execute(
            update(User)
            .where(User.id == user.id, User.free_beta_seen_at.is_(None))
            .values(free_beta_seen_at=func.now())
        )

    async def lock_operators(self, session: AsyncSession) -> set[str]:
        """The platform operators' ids, with each of their `users` rows locked
        until the transaction ends, in id order so two callers lock them in
        the same order. Backs "the server always keeps an operator", as
        `lock_admins` backs a workspace's keeping an admin."""
        result = await session.scalars(
            select(User.id)
            .where(User.role == "admin")
            .order_by(User.id)
            .with_for_update()
        )
        return set(result.all())

    async def get_all(self, session: AsyncSession) -> list[User]:
        result = await session.execute(select(User))
        return list(result.scalars().all())

    async def get_many(
        self, session: AsyncSession, user_ids: Collection[str]
    ) -> list[User]:
        """The users with these ids, in one query; ids with no user are left
        out."""
        if not user_ids:
            return []
        result = await session.execute(select(User).where(User.id.in_(user_ids)))
        return list(result.scalars().all())

    async def add_membership(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        user_id: str,
        role: str,
        organization_role: str,
    ) -> TenantMember:
        """Insert a `role` membership for `user_id` in `tenant_id`.

        Distinct from `ensure_membership`, which derives the role from the
        caller's global bit and is a no-op when a membership already exists:
        this is the explicit write for the two places that grant a *specific*
        role by a caller's own action — creating a workspace (the creator
        becomes its `admin`) and accepting an invitation (the invited role).
        It does not check for an existing row first; a caller that needs that
        checks before calling. Kept as the one place `TenantMember` is
        constructed (`tests/switch_core/test_seed_admin_membership.py` pins
        that), so a route never writes one directly.

        Joining a workspace makes `user_id` a member of its organization too,
        as `organization_role` when they are not one already
        (`_join_organization`).
        """
        membership = TenantMember(tenant_id=tenant_id, user_id=user_id, role=role)
        session.add(membership)
        await session.flush()
        await self._join_organization(
            session, tenant_id=tenant_id, user_id=user_id, role=organization_role
        )
        return membership

    async def add_organization_members(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        organization_id: str,
        user_ids: Collection[str] | None,
    ) -> list[str]:
        """Add a `member` row in `tenant_id` for each of `user_ids` still in
        `organization_id`, and return the IDs added. `None` means everyone.

        Reads the organization rows `FOR SHARE`, so it waits for a removal in
        progress and does not undo it."""
        members = (
            select(
                literal(tenant_id, TenantMember.tenant_id.type),
                OrganizationMember.user_id,
                literal("member", TenantMember.role.type),
            )
            .where(OrganizationMember.organization_id == organization_id)
            .order_by(OrganizationMember.user_id)
            .with_for_update(read=True, of=OrganizationMember)
        )
        if user_ids is not None:
            members = members.where(OrganizationMember.user_id.in_(user_ids))
        added = await session.execute(
            insert(TenantMember)
            .from_select(["tenant_id", "user_id", "role"], members)
            .on_conflict_do_nothing(index_elements=["tenant_id", "user_id"])
            .returning(TenantMember.user_id)
        )
        return sorted(added.scalars())

    async def _join_organization(
        self, session: AsyncSession, *, tenant_id: str, user_id: str, role: str
    ) -> None:
        """Make `user_id` a `role` member of `tenant_id`'s organization, if not one.

        An existing organization membership is left as it is: joining another
        workspace never changes someone's role in the organization. Runs on
        the workspace-bound session that wrote the workspace membership, whose
        organization `require_organization_id()` derives from the workspace,
        so the row passes the organization policy with nothing else bound.

        A workspace with no organization was created by a release from before
        organizations; it gets one from the revision that makes the column
        `NOT NULL`. Until then its members join no organization, and each one
        that would have is logged.
        """
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None:
            raise RuntimeError(f"Workspace {tenant_id} is not visible to this session")
        if tenant.organization_id is None:
            logger.warning(
                "Workspace %s belongs to no organization; user %s joined it "
                "without joining an organization",
                tenant_id,
                user_id,
            )
            return
        # Two joins into one organization (an invitation to one workspace, a
        # domain join to another) may both find no row; the second must not
        # fail its workspace membership on the first's insert.
        await session.execute(
            insert(OrganizationMember)
            .values(organization_id=tenant.organization_id, user_id=user_id, role=role)
            .on_conflict_do_nothing(index_elements=["organization_id", "user_id"])
        )

    async def tenant_role(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> str | None:
        """`user_id`'s membership role in `tenant_id`, or None if not a member.

        `TenantMember` is addressed by its whole primary key, so this is a
        plain `session.get` rather than a query — same shape as
        `ensure_membership`'s write.
        """
        membership = await session.get(TenantMember, (tenant_id, user_id))
        return membership.role if membership is not None else None

    async def organization_role(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> str | None:
        """`user_id`'s role in the organization `tenant_id` belongs to, or
        None if they are not its member.

        Asked of a workspace-bound session, whose organization the policy on
        `organization_members` derives from the workspace. A workspace from
        before organizations has none until the revision that makes
        `tenants.organization_id` `NOT NULL`; nobody holds a role in it, and
        the policy would refuse the read, so it is not made.
        """
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None or tenant.organization_id is None:
            return None
        member = await session.get(
            OrganizationMember, (tenant.organization_id, user_id)
        )
        return member.role if member is not None else None

    async def administers_by_role(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> bool:
        """Whether `user_id` administers `tenant_id` through a role they hold
        (a workspace admin membership, or `org_admin` of its
        organization), leaving the operator flag out. An operator who does
        not is there on `platform_access`."""
        return await self._administers(session, tenant_id, user_id, is_operator=False)

    async def _administers(
        self, session: AsyncSession, tenant_id: str, user_id: str, *, is_operator: bool
    ) -> bool:
        """`authz.administers_tenant`, reading the organization only when the
        membership row does not already answer: most callers are a
        workspace's own admins and members."""
        tenant_role = await self.tenant_role(session, tenant_id, user_id)
        if administers_tenant(
            is_operator=is_operator, tenant_role=tenant_role, organization_role=None
        ):
            return True
        return administers_tenant(
            is_operator=is_operator,
            tenant_role=tenant_role,
            organization_role=await self.organization_role(session, tenant_id, user_id),
        )

    async def effective_tenant_role(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> str | None:
        """The role `user_id` acts with in `tenant_id`: their membership role,
        or `ORGANIZATION_ADMIN_TENANT_ROLE` when they are the organization's
        `org_admin` and hold no higher role there. None when they hold
        neither."""
        role = await self.tenant_role(session, tenant_id, user_id)
        if role in TENANT_ADMIN_ROLES:
            return role
        return effective_tenant_role(
            tenant_role=role,
            organization_role=await self.organization_role(session, tenant_id, user_id),
        )

    async def list_tenant_members(
        self, session: AsyncSession
    ) -> list[tuple[User, TenantMember]]:
        """Every member of the session's bound tenant, joined with their user row.

        No `WHERE tenant_id = …` of its own: the policy on `tenant_members` is
        what narrows this, the same as `InvitationStore.list_for_tenant`.
        """
        result = await session.execute(
            select(User, TenantMember).join(
                TenantMember, TenantMember.user_id == User.id
            )
        )
        return [(row[0], row[1]) for row in result.all()]

    async def on_roster(
        self, session: AsyncSession, tenant_id: str, user_ids: Collection[str]
    ) -> set[str]:
        """Of `user_ids`, those `tenant_id`'s roster still lists, as
        `count_people` counts it: its members, and the `org_admin`s of its
        organization. Someone not among them has left the workspace, so
        whatever they still own there is theirs no longer to change.

        For the pages that name an owner: one read for every owner on them,
        and a second only for owners who are not members."""
        if not user_ids:
            return set()
        members = set(
            (
                await session.scalars(
                    select(TenantMember.user_id).where(
                        TenantMember.tenant_id == tenant_id,
                        TenantMember.user_id.in_(user_ids),
                    )
                )
            ).all()
        )
        others = set(user_ids) - members
        if not others:
            return members
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None or tenant.organization_id is None:
            return members
        org_admins = (
            await session.scalars(
                select(OrganizationMember.user_id).where(
                    OrganizationMember.organization_id == tenant.organization_id,
                    OrganizationMember.role == ORGANIZATION_ADMIN_ROLE,
                    OrganizationMember.user_id.in_(others),
                )
            )
        ).all()
        return members | set(org_admins)

    async def count_people(self, session: AsyncSession, tenant: Tenant) -> int:
        """How many people `tenant`'s roster lists: its members, and the
        `org_admin`s of its organization who are not one, each once."""
        members = select(TenantMember.user_id).where(
            TenantMember.tenant_id == tenant.id
        )
        people = (
            members
            if tenant.organization_id is None
            else members.union(
                select(OrganizationMember.user_id).where(
                    OrganizationMember.organization_id == tenant.organization_id,
                    OrganizationMember.role == ORGANIZATION_ADMIN_ROLE,
                )
            )
        )
        return (
            await session.scalar(select(func.count()).select_from(people.subquery()))
        ) or 0

    async def count_admins(self, session: AsyncSession) -> int:
        """How many `admin` memberships the session's bound tenant has, locking
        nothing. For reporting how things stand; a write that must keep an admin
        counts with `lock_admins` instead."""
        return (
            await session.scalar(
                select(func.count())
                .select_from(TenantMember)
                .where(TenantMember.role == "admin")
            )
            or 0
        )

    async def admin_names(self, session: AsyncSession, tenant: Tenant) -> list[str]:
        """The names of `tenant`'s admins by membership, sorted, leaving out
        its organization's `org_admin`s, who administer it without needing
        to be named."""
        query = (
            select(User.name)
            .join(TenantMember, TenantMember.user_id == User.id)
            .where(TenantMember.tenant_id == tenant.id, TenantMember.role == "admin")
        )
        if tenant.organization_id is not None:
            query = query.where(
                User.id.not_in(
                    select(OrganizationMember.user_id).where(
                        OrganizationMember.organization_id == tenant.organization_id,
                        OrganizationMember.role == ORGANIZATION_ADMIN_ROLE,
                    )
                )
            )
        return sorted((await session.scalars(query)).all(), key=str.casefold)

    async def lock_admins(self, session: AsyncSession) -> int:
        """How many `admin` memberships the session's bound tenant has, with
        each of those rows locked until the transaction ends.

        Backs "a workspace must always have an admin": removing or demoting a
        member is refused when they are the one row this counts. The lock is
        what makes that hold when two admins act at once: without it, each of
        two concurrent demotions counts two admins and both commit. With it,
        the second waits for the first, and its count leaves out the row the
        first demoted or removed. In user order, so two callers lock the rows
        in the same order.
        """
        result = await session.scalars(
            select(TenantMember.user_id)
            .where(TenantMember.role == "admin")
            .order_by(TenantMember.user_id)
            .with_for_update()
        )
        return len(result.all())

    async def administers(self, session: AsyncSession, user: User) -> bool:
        """Whether `user` may administer the tenant bound to `session`'s
        context — the operator bypass, an admin membership in it, or
        `org_admin` of its organization.

        See `authz.administers_tenant`, which this composes with a read of the
        one membership row that can answer "in *this* tenant".

        Raises:
            RuntimeError: no tenant is bound. The question has no
                tenant-independent answer: half of it is a membership row that
                cannot be read without one. Answering on the operator bit
                alone would quietly demote a workspace admin to a plain
                member, and the symptom — a 403 on their own workspace — says
                nothing about why.
        """
        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise RuntimeError(
                "administers requires a bound tenant; whether someone may "
                "administer a workspace is only answerable about a particular "
                "one"
            )
        return await self._administers(
            session, tenant_id, user.id, is_operator=user.role == "admin"
        )
