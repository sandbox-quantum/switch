from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from sqlalchemy import (
    CursorResult,
    and_,
    case,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.account_links import (
    LINK_CODE_TTL,
    PROMPT_LIMIT,
    PROMPT_WINDOW,
    hash_link_code,
    new_link_code,
    normalise_link_code,
)
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import (
    Client,
    ClientRoom,
    ExternalUser,
    ExternalUserClaim,
    ExternalUserLinkRequest,
    Room,
    RoomAdmin,
    User,
    require_tenant_id,
)
from switch_core.db.stores.user_store import UserStore


class NoSuchLink(LookupError):
    """There was no link, or no waiting one, between this account and user."""


class CodeNotAccepted(LookupError):
    """A link code confirms nothing: not a code, wrong or expired for this
    account, or for someone no longer in the workspace."""


@dataclass(frozen=True)
class LinkRelease:
    """What unlinking dropped: a claim that counted, a request that was
    waiting, or both."""

    claim: bool
    request: bool


def claimed_handle(claimed: Iterable[ExternalUser], bridge_id: str) -> str | None:
    """The handle to mention a person by on `bridge_id`, from the accounts
    they have claimed (`ExternalUserStore.get_by_user`); None when they have
    claimed none there. Claiming is not exclusive and one person may hold
    several accounts on a bridge, so the first by name is taken: a second
    account cannot change who is mentioned between one message and the
    next."""
    here = sorted(u.external_username for u in claimed if u.bridge_id == bridge_id)
    return here[0] if here else None


class ExternalUserStore:
    async def create(self, session: AsyncSession, user: ExternalUser) -> ExternalUser:
        session.add(user)
        await session.flush()
        return user

    async def is_bridge_user(
        self, session: AsyncSession, bridge_id: str, transport_user_id: str
    ) -> bool:
        """Whether `transport_user_id` is the human actor of a person on this
        bridge."""
        result = await session.execute(
            select(ExternalUser.id)
            .join(Client, Client.id == ExternalUser.client_id)
            .where(
                ExternalUser.bridge_id == bridge_id,
                Client.transport_user_id == transport_user_id,
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def get(self, session: AsyncSession, user_id: str) -> ExternalUser | None:
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(ExternalUser).where(
                ExternalUser.id == user_id,
                ExternalUser.tenant_id == tenant_id,
            )
        )
        return result.scalar_one_or_none()

    async def rename(
        self, session: AsyncSession, user_id: str, external_username: str
    ) -> None:
        """Correct the name a person is filed under on their bridge.

        Their `external_user_id` is what identifies them and does not change,
        so claims and room membership are untouched; this is only the label —
        which matters because it is what agents address them by.
        """
        user = await self.get(session, user_id)
        if user is not None:
            user.external_username = external_username

    async def get_by_external_id(
        self, session: AsyncSession, bridge_id: str, external_user_id: str
    ) -> ExternalUser | None:
        result = await session.execute(
            select(ExternalUser).where(
                ExternalUser.bridge_id == bridge_id,
                ExternalUser.external_user_id == external_user_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_bridge(
        self, session: AsyncSession, bridge_id: str
    ) -> list[ExternalUser]:
        result = await session.execute(
            select(ExternalUser).where(ExternalUser.bridge_id == bridge_id)
        )
        return list(result.scalars().all())

    async def count_by_bridge(self, session: AsyncSession, bridge_id: str) -> int:
        result = await session.execute(
            select(func.count())
            .select_from(ExternalUser)
            .where(ExternalUser.bridge_id == bridge_id)
        )
        return int(result.scalar_one())

    async def get_by_bridges(
        self, session: AsyncSession, bridge_ids: Collection[str]
    ) -> list[ExternalUser]:
        """`get_by_bridge` for several bridges in one query."""
        if not bridge_ids:
            return []
        result = await session.execute(
            select(ExternalUser).where(ExternalUser.bridge_id.in_(bridge_ids))
        )
        return list(result.scalars().all())

    async def get_by_bridge_and_names(
        self, session: AsyncSession, bridge_id: str, usernames: list[str]
    ) -> list[ExternalUser]:
        if not usernames:
            return []
        result = await session.execute(
            select(ExternalUser).where(
                ExternalUser.bridge_id == bridge_id,
                ExternalUser.external_username.in_(usernames),
            )
        )
        return list(result.scalars().all())

    async def get_by_transport_user_id(
        self, session: AsyncSession, bridge_id: str, transport_user_id: str
    ) -> ExternalUser | None:
        """The person on this bridge whose human actor is
        `transport_user_id`, or None."""
        result = await session.execute(
            select(ExternalUser)
            .join(Client, Client.id == ExternalUser.client_id)
            .where(
                ExternalUser.bridge_id == bridge_id,
                Client.transport_user_id == transport_user_id,
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_by_client_id(
        self, session: AsyncSession, client_id: str
    ) -> ExternalUser | None:
        result = await session.execute(
            select(ExternalUser).where(ExternalUser.client_id == client_id)
        )
        return result.scalar_one_or_none()

    async def get_by_room(
        self, session: AsyncSession, room_id: str
    ) -> list[ExternalUser]:
        result = await session.execute(
            select(ExternalUser)
            .join(ClientRoom, ClientRoom.client_id == ExternalUser.client_id)
            .where(ClientRoom.room_id == room_id)
        )
        return list(result.scalars().all())

    async def get_by_user(
        self, session: AsyncSession, switch_user_id: str
    ) -> list[ExternalUser]:
        """Every platform identity claimed by this Switch user, across bridges."""
        result = await session.execute(
            select(ExternalUser)
            .join(
                ExternalUserClaim,
                ExternalUserClaim.external_user_id == ExternalUser.id,
            )
            .where(ExternalUserClaim.user_id == switch_user_id)
        )
        return list(result.scalars().all())

    async def get_verified_by_user(
        self, session: AsyncSession, switch_user_id: str
    ) -> list[ExternalUser]:
        """The platform identities this Switch user has confirmed are theirs,
        across bridges. Unlike `get_by_user`, a claim never confirmed is left
        out: for anything that reaches the person through the account, such
        as mentioning them so the platform notifies it."""
        result = await session.execute(
            select(ExternalUser)
            .join(
                ExternalUserClaim,
                ExternalUserClaim.external_user_id == ExternalUser.id,
            )
            .where(
                ExternalUserClaim.user_id == switch_user_id,
                ExternalUserClaim.verified_at.is_not(None),
            )
        )
        return list(result.scalars().all())

    async def verified_claimant_ids(
        self, session: AsyncSession, external_user_id: str
    ) -> list[str]:
        """The Switch users who have confirmed this platform identity is
        theirs. Unlike `claimant_ids`, a claim nobody confirmed is left out:
        for anything that treats the identity as that person, such as
        reporting what it does as theirs."""
        result = await session.execute(
            select(ExternalUserClaim.user_id).where(
                ExternalUserClaim.external_user_id == external_user_id,
                ExternalUserClaim.verified_at.is_not(None),
            )
        )
        return list(result.scalars().all())

    async def claimant_ids(
        self, session: AsyncSession, external_user_id: str
    ) -> list[str]:
        """The Switch users who have claimed this platform identity.

        More than one is allowed and expected: see `ExternalUserClaim`.
        """
        result = await session.execute(
            select(ExternalUserClaim.user_id).where(
                ExternalUserClaim.external_user_id == external_user_id
            )
        )
        return list(result.scalars().all())

    async def claims_of_user(
        self, session: AsyncSession, switch_user_id: str
    ) -> list[tuple[ExternalUser, ExternalUserClaim]]:
        """`get_by_user` with each claim, for callers that show whether it was
        verified."""
        result = await session.execute(
            select(ExternalUser, ExternalUserClaim)
            .join(
                ExternalUserClaim,
                ExternalUserClaim.external_user_id == ExternalUser.id,
            )
            .where(ExternalUserClaim.user_id == switch_user_id)
        )
        return [(external, claim) for external, claim in result.tuples()]

    async def claims_for(
        self, session: AsyncSession, external_user_ids: list[str]
    ) -> dict[str, list[ExternalUserClaim]]:
        """The claims on several identities at once, to avoid a query per row
        when listing a bridge's users."""
        if not external_user_ids:
            return {}
        result = await session.execute(
            select(ExternalUserClaim).where(
                ExternalUserClaim.external_user_id.in_(external_user_ids),
                ExternalUserClaim.tenant_id == require_tenant_id(),
            )
        )
        claims: dict[str, list[ExternalUserClaim]] = {}
        for claim in result.scalars():
            claims.setdefault(claim.external_user_id, []).append(claim)
        return claims

    async def get_claim(
        self, session: AsyncSession, external_user_id: str, switch_user_id: str
    ) -> ExternalUserClaim | None:
        """The claim as the database has it now, not as this session last saw
        it: a confirmation committed elsewhere a moment ago has to show."""
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(ExternalUserClaim)
            .where(
                ExternalUserClaim.external_user_id == external_user_id,
                ExternalUserClaim.user_id == switch_user_id,
                ExternalUserClaim.tenant_id == tenant_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def release(
        self, session: AsyncSession, external_user: ExternalUser, switch_user_id: str
    ) -> LinkRelease:
        """Drop one Switch user's claim on this account, and any request to
        link them to it, leaving anyone else's in place.

        Says which of the two there was, and raises `NoSuchLink` when there
        was neither, so a mistyped user id is not reported as an unlink.

        The request goes first: confirming a link locks the request and then
        writes the claim, and taking the two in the other order here could
        deadlock against it.
        """
        tenant_id = require_tenant_id()
        requests = await session.execute(
            delete(ExternalUserLinkRequest).where(
                ExternalUserLinkRequest.external_user_id == external_user.id,
                ExternalUserLinkRequest.user_id == switch_user_id,
                ExternalUserLinkRequest.tenant_id == tenant_id,
            )
        )
        claims = await session.execute(
            delete(ExternalUserClaim).where(
                ExternalUserClaim.external_user_id == external_user.id,
                ExternalUserClaim.user_id == switch_user_id,
                ExternalUserClaim.tenant_id == tenant_id,
            )
        )
        await session.flush()
        released = LinkRelease(
            claim=cast("CursorResult[Any]", claims).rowcount > 0,
            request=cast("CursorResult[Any]", requests).rowcount > 0,
        )
        if not released.claim and not released.request:
            raise NoSuchLink(
                f"User {switch_user_id} has no link to account {external_user.id}"
            )
        return released

    async def unconfirmed_claims(
        self, session: AsyncSession, bridge_id: str
    ) -> list[tuple[ExternalUser, ExternalUserClaim]]:
        """The claims on this bridge made before links needed confirming,
        which count until their owners confirm them or an admin requires it."""
        result = await session.execute(
            select(ExternalUser, ExternalUserClaim)
            .join(
                ExternalUserClaim,
                ExternalUserClaim.external_user_id == ExternalUser.id,
            )
            .where(
                ExternalUser.bridge_id == bridge_id,
                ExternalUserClaim.verified_at.is_(None),
            )
        )
        return [(external, claim) for external, claim in result.tuples()]

    async def require_confirmation(
        self,
        session: AsyncSession,
        bridge_id: str,
        links: list[tuple[str, str]],
        requested_by_user_id: str,
    ) -> list[tuple[str, str]]:
        """Stop trusting these claims on this bridge, each an
        `(external_user_id, user_id)` pair made before links needed
        confirming, turning each into a request its owner confirms with a
        code. Returns the pairs moved.

        Only the pairs named: an admin agrees to demote the people they were
        shown, and a claim that appeared since is left alone. A pair that has
        been confirmed since, or is on another bridge, is skipped. A request
        already waiting (its owner started confirming) is kept, code and all.

        The requests are written before the claims go, the order a
        confirmation takes the two in, so the two cannot deadlock; and a claim
        is only deleted where its request now exists, so none is lost between
        the two statements.
        """
        if not links:
            return []
        named = tuple_(
            ExternalUserClaim.external_user_id, ExternalUserClaim.user_id
        ).in_(links)
        on_bridge = ExternalUserClaim.external_user_id.in_(
            select(ExternalUser.id).where(ExternalUser.bridge_id == bridge_id)
        )
        unconfirmed = ExternalUserClaim.verified_at.is_(None)
        await session.execute(
            pg_insert(ExternalUserLinkRequest)
            .from_select(
                ["tenant_id", "external_user_id", "user_id", "requested_by_user_id"],
                select(
                    ExternalUserClaim.tenant_id,
                    ExternalUserClaim.external_user_id,
                    ExternalUserClaim.user_id,
                    literal(requested_by_user_id),
                ).where(named, on_bridge, unconfirmed),
            )
            .on_conflict_do_nothing(index_elements=["external_user_id", "user_id"])
        )
        waiting = (
            select(ExternalUserLinkRequest.external_user_id)
            .where(
                ExternalUserLinkRequest.external_user_id
                == ExternalUserClaim.external_user_id,
                ExternalUserLinkRequest.user_id == ExternalUserClaim.user_id,
            )
            .exists()
        )
        moved = await session.execute(
            delete(ExternalUserClaim)
            .where(named, on_bridge, unconfirmed, waiting)
            .returning(ExternalUserClaim.external_user_id, ExternalUserClaim.user_id)
        )
        pairs = [(external_user_id, user_id) for external_user_id, user_id in moved]
        await session.flush()
        return pairs

    # ── Link requests (CHOO-3881) ────────────────────────────────────────────

    async def request_link(
        self,
        session: AsyncSession,
        external_user: ExternalUser,
        switch_user_id: str,
        requested_by_user_id: str,
    ) -> ExternalUserLinkRequest:
        """Start linking this account to a Switch user, pending the account's
        confirmation.

        Asking again keeps the request that is already waiting, code, who
        started it and all: the person shown as having started a link is the
        one who did.
        """
        tenant_id = require_tenant_id()
        await session.execute(
            pg_insert(ExternalUserLinkRequest)
            .values(
                tenant_id=tenant_id,
                external_user_id=external_user.id,
                user_id=switch_user_id,
                requested_by_user_id=requested_by_user_id,
            )
            .on_conflict_do_nothing(index_elements=["external_user_id", "user_id"])
        )
        await session.flush()
        result = await session.execute(
            select(ExternalUserLinkRequest)
            .where(
                ExternalUserLinkRequest.external_user_id == external_user.id,
                ExternalUserLinkRequest.user_id == switch_user_id,
                ExternalUserLinkRequest.tenant_id == tenant_id,
            )
            .execution_options(populate_existing=True)
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise RuntimeError("A link request was written but could not be read back")
        return request

    async def has_link_request(
        self, session: AsyncSession, external_user: ExternalUser
    ) -> bool:
        """Whether a link is waiting for this account, expired or not."""
        return bool(
            await session.scalar(
                select(
                    exists().where(
                        ExternalUserLinkRequest.external_user_id == external_user.id
                    )
                )
            )
        )

    async def get_link_request(
        self, session: AsyncSession, external_user_id: str, switch_user_id: str
    ) -> ExternalUserLinkRequest | None:
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(ExternalUserLinkRequest).where(
                ExternalUserLinkRequest.external_user_id == external_user_id,
                ExternalUserLinkRequest.user_id == switch_user_id,
                ExternalUserLinkRequest.tenant_id == tenant_id,
            )
        )
        return result.scalar_one_or_none()

    async def lock_link_request(
        self, session: AsyncSession, external_user_id: str, switch_user_id: str
    ) -> ExternalUserLinkRequest | None:
        """The request as the database has it now, locked until the
        transaction ends.

        For a caller about to change or confirm it while a code may be
        redeemed, or the request cancelled, at the same moment. Read past the
        session's identity map, which may hold a copy from before either.
        """
        tenant_id = require_tenant_id()
        result = await session.execute(
            select(ExternalUserLinkRequest)
            .where(
                ExternalUserLinkRequest.external_user_id == external_user_id,
                ExternalUserLinkRequest.user_id == switch_user_id,
                ExternalUserLinkRequest.tenant_id == tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def cancel_link_request(
        self, session: AsyncSession, external_user: ExternalUser, switch_user_id: str
    ) -> None:
        """Drop a request waiting for the account to confirm it, leaving any
        claim the pair already has (one made before links needed confirming)
        as it is. Raises `NoSuchLink` when nothing was waiting."""
        result = await session.execute(
            delete(ExternalUserLinkRequest).where(
                ExternalUserLinkRequest.external_user_id == external_user.id,
                ExternalUserLinkRequest.user_id == switch_user_id,
                ExternalUserLinkRequest.tenant_id == require_tenant_id(),
            )
        )
        await session.flush()
        if cast("CursorResult[Any]", result).rowcount == 0:
            raise NoSuchLink(
                f"User {switch_user_id} has no link to account {external_user.id} "
                "waiting to be confirmed"
            )

    async def link_requests_of_user(
        self, session: AsyncSession, switch_user_id: str
    ) -> list[tuple[ExternalUser, ExternalUserLinkRequest]]:
        """Every account waiting to confirm a new link to this Switch user.

        Leaves out a request to confirm a claim that already exists, made
        before links needed confirming: that link counts already, and is
        listed with the claims.
        """
        claimed = (
            select(ExternalUserClaim.external_user_id)
            .where(
                ExternalUserClaim.external_user_id
                == ExternalUserLinkRequest.external_user_id,
                ExternalUserClaim.user_id == ExternalUserLinkRequest.user_id,
            )
            .exists()
        )
        result = await session.execute(
            select(ExternalUser, ExternalUserLinkRequest)
            .join(
                ExternalUserLinkRequest,
                ExternalUserLinkRequest.external_user_id == ExternalUser.id,
            )
            .where(ExternalUserLinkRequest.user_id == switch_user_id, ~claimed)
        )
        return [(external, request) for external, request in result.tuples()]

    async def issue_link_code(
        self, session: AsyncSession, request: ExternalUserLinkRequest
    ) -> tuple[str, datetime]:
        """A fresh code for this request, replacing any code issued before.

        Returns the code, which is never stored, and when it stops working.
        """
        code = new_link_code()
        normalised = normalise_link_code(code)
        if normalised is None:
            raise RuntimeError(f"Generated a link code that does not parse: {code!r}")
        request.code_hash = hash_link_code(normalised)
        # A prompt belongs to the code it was sent with: a newer code retires
        # the older prompt's buttons, whether or not a new prompt goes out.
        request.prompt_token = None
        request.prompt_choices = None
        request.prompt_number = None
        # The database's clock, since the database's clock is what a redeem
        # compares it to.
        request.code_expires_at = func.now() + LINK_CODE_TTL  # type: ignore[assignment]
        await session.flush()
        await session.refresh(request, ["code_expires_at"])
        if request.code_expires_at is None:
            raise RuntimeError("A link code was issued but its expiry was not stored")
        return code, request.code_expires_at

    async def redeem_link_code(
        self,
        session: AsyncSession,
        external_user: ExternalUser,
        code: str,
        user_store: UserStore,
    ) -> ExternalUserLinkRequest:
        """Confirm the link this code was issued for, if it was issued for
        this account, has not expired, and is for someone who still stands in
        the workspace.

        The request becomes a verified claim, upgrading an unverified one in
        place. Raises `CodeNotAccepted` when nothing matches, which the caller
        reports without saying which part was wrong.

        Standing is checked here as well as when the link was started, because
        a request outlives a member's removal from the workspace and the claim
        it turns into decides who the account is recognised as. It is asked of
        `user_store` rather than read from `tenant_members`, because an
        organization's `org_admin` stands in its workspaces without a
        membership row there, and a link to them is started the same way.
        """
        normalised = normalise_link_code(code)
        if normalised is None:
            raise CodeNotAccepted("That is not a link code")
        result = await session.execute(
            select(ExternalUserLinkRequest)
            .where(
                ExternalUserLinkRequest.external_user_id == external_user.id,
                ExternalUserLinkRequest.code_hash == hash_link_code(normalised),
                ExternalUserLinkRequest.code_expires_at > func.now(),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise CodeNotAccepted(
                f"No unexpired code like that is waiting for account {external_user.id}"
            )
        if (
            await user_store.effective_tenant_role(
                session, request.tenant_id, request.user_id
            )
            is None
        ):
            raise CodeNotAccepted(
                f"User {request.user_id} no longer stands in the workspace"
            )
        await self.confirm_link_request(session, request)
        return request

    async def attach_link_prompt(
        self,
        session: AsyncSession,
        request: ExternalUserLinkRequest,
        *,
        token: str,
        number: int,
        choices: list[int],
    ) -> None:
        """Record the prompt about to be sent for this request's current code
        (CHOO-4121), replacing any sent before."""
        request.prompt_token = token
        request.prompt_number = number
        request.prompt_choices = choices
        await session.flush()

    async def take_link_prompt_allowance(
        self, session: AsyncSession, external_user: ExternalUser
    ) -> bool:
        """Count one prompt against this account's allowance, or say there is
        none left in the current window.

        One statement, so two requests at the same moment cannot both read a
        count under the limit and both send.
        """
        window_open = and_(
            ExternalUser.link_prompt_window_started_at.is_not(None),
            ExternalUser.link_prompt_window_started_at > func.now() - PROMPT_WINDOW,
        )
        result = await session.execute(
            update(ExternalUser)
            .where(
                ExternalUser.id == external_user.id,
                or_(~window_open, ExternalUser.link_prompts_sent < PROMPT_LIMIT),
            )
            .values(
                link_prompts_sent=case(
                    (window_open, ExternalUser.link_prompts_sent + 1), else_=1
                ),
                link_prompt_window_started_at=case(
                    (window_open, ExternalUser.link_prompt_window_started_at),
                    else_=func.now(),
                ),
            )
            .returning(ExternalUser.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def lock_link_request_by_prompt(
        self, session: AsyncSession, token: str
    ) -> tuple[ExternalUserLinkRequest, ExternalUser, bool] | None:
        """The request a prompt's button names, locked until the transaction
        ends, with its account and whether its code is still live. None when no
        request carries the token: it was answered, cancelled, or replaced by a
        newer code."""
        result = await session.execute(
            select(
                ExternalUserLinkRequest,
                ExternalUser,
                ExternalUserLinkRequest.code_expires_at > func.now(),
            )
            .join(
                ExternalUser,
                ExternalUser.id == ExternalUserLinkRequest.external_user_id,
            )
            .where(ExternalUserLinkRequest.prompt_token == token)
            .with_for_update(of=ExternalUserLinkRequest)
            .execution_options(populate_existing=True)
        )
        row = result.first()
        if row is None:
            return None
        request, account, live = row
        return request, account, bool(live)

    async def lock_link_request_by_offer(
        self,
        session: AsyncSession,
        *,
        bridge_id: str,
        external_user_id: str,
        choices: list[int],
    ) -> tuple[ExternalUserLinkRequest, ExternalUser, bool] | None:
        """The request a prompt that carries no token names, locked as
        `lock_link_request_by_prompt` locks it: the one for this account on
        this connection whose prompt offered `choices`, in that order. None
        when none did: answered, cancelled, or replaced by a newer code, whose
        prompt offers new numbers."""
        result = await session.execute(
            select(
                ExternalUserLinkRequest,
                ExternalUser,
                ExternalUserLinkRequest.code_expires_at > func.now(),
            )
            .join(
                ExternalUser,
                ExternalUser.id == ExternalUserLinkRequest.external_user_id,
            )
            .where(
                ExternalUser.bridge_id == bridge_id,
                ExternalUser.external_user_id == external_user_id,
                ExternalUserLinkRequest.prompt_token.is_not(None),
                ExternalUserLinkRequest.prompt_choices == choices,
            )
            .order_by(ExternalUserLinkRequest.created_at.desc())
            .limit(1)
            .with_for_update(of=ExternalUserLinkRequest)
            .execution_options(populate_existing=True)
        )
        row = result.first()
        if row is None:
            return None
        request, account, live = row
        return request, account, bool(live)

    async def confirm_link_request(
        self, session: AsyncSession, request: ExternalUserLinkRequest
    ) -> None:
        """Turn a request the account has proved into a verified claim.

        Idempotent on the claim, and never a conflict: claiming an account
        someone else has also claimed is allowed by design, and an unverified
        claim of the same pair is upgraded in place. Left to the database
        rather than a read-then-write, so two confirmations race to the same
        row instead of to a primary-key violation.
        """
        await session.execute(
            pg_insert(ExternalUserClaim)
            .values(
                tenant_id=request.tenant_id,
                external_user_id=request.external_user_id,
                user_id=request.user_id,
                verified_at=func.now(),
            )
            .on_conflict_do_update(
                index_elements=["external_user_id", "user_id"],
                set_={"verified_at": func.now()},
            )
        )
        await session.delete(request)
        await session.flush()
        await self.assign_ownerless_rooms_for_external_user(
            session,
            tenant_id=request.tenant_id,
            external_user_record_id=request.external_user_id,
        )

    async def assign_ownerless_rooms_for_external_user(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        external_user_record_id: str,
    ) -> list[str]:
        """Assign ownership of ownerless rooms bridged by this external account
        when exactly one active workspace member has a verified claim on it."""
        account = await session.get(ExternalUser, external_user_record_id)
        if account is None or account.tenant_id != tenant_id:
            return []
        verified_claimants = list(
            await session.scalars(
                select(ExternalUserClaim.user_id).where(
                    ExternalUserClaim.tenant_id == tenant_id,
                    ExternalUserClaim.external_user_id == account.id,
                    ExternalUserClaim.verified_at.is_not(None),
                )
            )
        )
        users = UserStore()
        active_claimants: list[str] = []
        for user_id in dict.fromkeys(verified_claimants):
            if await users.effective_tenant_role(session, tenant_id, user_id) is None:
                continue
            user = await session.get(User, user_id)
            if user is None or user.suspended_at is not None:
                continue
            active_claimants.append(user_id)
        if len(active_claimants) != 1:
            return []

        sole_owner_id = active_claimants[0]
        rooms = list(
            await session.scalars(
                select(Room)
                .where(
                    Room.tenant_id == tenant_id,
                    Room.bridge_id == account.bridge_id,
                    Room.created_by_external_user_id == account.external_user_id,
                    Room.owner_id.is_(None),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        assigned: list[str] = []
        for room in rooms:
            if "chat_operation_id" in (room.metadata_ or {}):
                continue
            room.owner_id = sole_owner_id
            await session.execute(
                delete(RoomAdmin).where(
                    RoomAdmin.tenant_id == tenant_id,
                    RoomAdmin.room_id == room.id,
                    RoomAdmin.user_id == sole_owner_id,
                )
            )
            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=sole_owner_id,
                action=AuditAction.OWNERSHIP_TRANSFERRED,
                target_type="room",
                target_id=room.id,
                details={
                    "from": None,
                    "to": sole_owner_id,
                    "reason": "external_user_linked",
                    "agent_key_reissued": False,
                },
            )
            assigned.append(room.id)
        if assigned:
            await session.flush()
        return assigned

    async def carry_claims(
        self,
        session: AsyncSession,
        *,
        from_external_user_id: str,
        to_external_user_id: str,
    ) -> list[str]:
        """Give one account record the claims on another that is the same
        platform account reached through another connection, as a room moving
        between two apps in one Slack org finds everyone in it: a person who
        linked their account through the old app is recognised through the
        new one, and confirmed as far as they had confirmed it. A claim the
        new record has already stays, verified if either was. Returns the
        Switch users whose claim it gave or verified."""
        tenant_id = require_tenant_id()
        theirs = select(
            ExternalUserClaim.tenant_id,
            literal(to_external_user_id),
            ExternalUserClaim.user_id,
            ExternalUserClaim.created_at,
            ExternalUserClaim.verified_at,
        ).where(
            ExternalUserClaim.tenant_id == tenant_id,
            ExternalUserClaim.external_user_id == from_external_user_id,
        )
        statement = pg_insert(ExternalUserClaim).from_select(
            ["tenant_id", "external_user_id", "user_id", "created_at", "verified_at"],
            theirs,
        )
        result = await session.execute(
            statement.on_conflict_do_update(
                index_elements=["external_user_id", "user_id"],
                set_={"verified_at": statement.excluded.verified_at},
                where=(
                    ExternalUserClaim.verified_at.is_(None)
                    & statement.excluded.verified_at.is_not(None)
                ),
            ).returning(ExternalUserClaim.user_id)
        )
        carried = list(result.scalars().all())
        await session.flush()
        if carried:
            await self.assign_ownerless_rooms_for_external_user(
                session,
                tenant_id=tenant_id,
                external_user_record_id=to_external_user_id,
            )
        return carried

    async def delete(self, session: AsyncSession, user_id: str) -> None:
        user = await self.get(session, user_id)
        if user is not None:
            await session.delete(user)
            await session.flush()

    async def delete_by_bridge(self, session: AsyncSession, bridge_id: str) -> None:
        await session.execute(
            delete(ExternalUser).where(
                ExternalUser.bridge_id == bridge_id,
                ExternalUser.tenant_id == require_tenant_id(),
            )
        )
        await session.flush()
