"""Answers to request cards, given on a platform, recorded against the request.

The inbound half of `bridge_publisher`. A press carries the card's token and
the option, or, on a platform whose vote cannot carry a token (a Signal or
Zulip poll, which is the card's own post), the positions voted for, and the
card is found by its post; a typed answer names the card by its handle (`A3 yes`, `A3 q1=2
q2=use staging`), or is a bare "yes" / "no" as the first reply to an approval
card, or is one option of a single-question card, word for word or by number,
replied in that card's thread. Either resolves to one `approval_request_posts` row, and from there to
the request itself, which `AgentSessionActivityService.answer_approval` checks:
open, unexpired, fits what was asked, and from someone who may address the
agent.

`None` from either entry point means the event is not an answer to a card
of this kind, and the caller carries on with whatever else it might be. A
vote with no token whose poll names no card is refused instead: nothing else
takes a vote up.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.models import InboundInteraction, InboundMessage
from switch_core.bridges.collaboration.session.form import (
    Unanswerable,
    posted_form,
    resolve_picked_positions,
    resolve_plain_reply,
    resolve_pressed_option,
    resolve_pressed_position,
    resolve_text_answer,
    takes_a_bare_decision,
)
from switch_core.bridges.collaboration.session.refusal import InboundActor, Refused
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    parse_answer_action,
    parse_answer_position,
)
from switch_core.bridges.collaboration.session.text import (
    TextAnswer,
    parse_text_answer,
)
from switch_core.db.models import (
    ApprovalRequest,
    ApprovalRequestPost,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.session_activity_post_store import ApprovalRequestPostStore
from switch_core.db.stores.session_activity_store import ApprovalRequestStore
from switch_core.session_activity.cards import approval_request
from switch_core.session_activity.publisher import HANDLE_PREFIX
from switch_core.session_activity.service import (
    AgentSessionActivityService,
    PlatformPerson,
)
from switch_core.sessions.contract import RequestResult
from switch_core.sessions.errors import SessionError

logger = logging.getLogger(__name__)

_NO_IDENTITY = "Switch does not know who this account belongs to"
_UNKNOWN_POLL = "Switch no longer knows what that poll asked"
#: Said in a direct chat only, the one place a link prompt's poll is sent.
_UNKNOWN_POLL_DIRECT = (
    f"{_UNKNOWN_POLL}. If you were linking this account, start again in "
    "Switch, or use the code it shows"
)


@dataclass(frozen=True)
class Waiting:
    """A card is waiting on an answer from the person who just spoke."""

    text: str
    card_ref: str | None


@dataclass(frozen=True)
class Answered:
    """The answer was recorded. The card redraws itself from the change."""

    handle: str


def _picked(form: dict[str, Any], picked: list[str]) -> RequestResult | Unanswerable:
    """The answer a list of ticked positions comes to.

    Read as strictly as a single position is: ASCII digits and nothing else,
    because what arrives is whatever the platform handed back.
    """
    if not all(value.isascii() and value.isdecimal() for value in picked):
        return Unanswerable("that list named something the card did not offer")
    return resolve_picked_positions(form, [int(value) for value in picked])


def _voted_on(interaction: InboundInteraction) -> str | None:
    """The post a vote with no token was cast on, where the card is that post
    (a Signal or Zulip poll): the picks control, with positions and no token.
    None for every other press, which names its card by its token."""
    if (
        interaction.action_id != PICKS_ACTION
        or interaction.value
        or not interaction.picked
    ):
        return None
    return interaction.message_ref


def _takes_several(form: dict[str, Any]) -> bool:
    """Whether the card asks one question that takes as many options as
    apply, the one card a list of ticks answers (`resolve_picked_positions`)."""
    questions = form.get("questions") if form.get("kind") == "questions" else None
    return (
        isinstance(questions, list)
        and len(questions) == 1
        and isinstance(questions[0], dict)
        and bool(questions[0].get("multiSelect"))
    )


def _voted(form: dict[str, Any], picked: list[str]) -> RequestResult | Unanswerable:
    """The answer a vote on the card's own post comes to: on a card that
    takes one option, a single position, as a press on it would be; on one
    that takes several, the positions ticked (`_picked`). Several positions on
    a card that takes one are refused there."""
    if len(picked) != 1 or _takes_several(form):
        return _picked(form, picked)
    [value] = picked
    if not (value.isascii() and value.isdecimal()):
        return Unanswerable("that vote named something the card did not offer")
    return resolve_pressed_position(form, int(value))


class ApprovalAnswers:
    def __init__(
        self,
        *,
        bridge_id: str,
        service: AgentSessionActivityService,
        session_factory: async_sessionmaker[AsyncSession],
        identify: Callable[[InboundActor], Awaitable[str | None]],
        is_first_reply: Callable[[str, str, str], Awaitable[bool]],
        is_direct_chat: Callable[[str], bool],
    ) -> None:
        self._bridge_id = bridge_id
        self._service = service
        self._sessions = session_factory
        self._identify = identify
        self._is_first_reply = is_first_reply
        self._is_direct_chat = is_direct_chat
        self._posts = ApprovalRequestPostStore()
        self._approvals = ApprovalRequestStore()
        self._noticed: set[tuple[str, str, str]] = set()

    async def for_press(
        self, interaction: InboundInteraction
    ) -> Answered | Refused | None:
        picks = interaction.action_id == PICKS_ACTION
        pressed: str | int | None = parse_answer_action(interaction.action_id)
        if pressed is None:
            pressed = parse_answer_position(interaction.action_id)
        if pressed is None and not picks:
            return None
        voted_on = _voted_on(interaction)
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            if voted_on is not None:
                post = await self._posts.get_by_post(
                    db, self._bridge_id, interaction.channel_id, voted_on
                )
            else:
                post = await self._posts.get_by_token(
                    db, self._bridge_id, interaction.value
                )
            if post is None:
                if voted_on is not None:
                    return self._unknown_poll(interaction, voted_on)
                return None
            row = await self._request_of(db, post)
        if (
            interaction.channel_id != post.external_channel_id
            or interaction.message_ref != post.external_post_id
        ):
            logger.warning(
                "Refusing a press for card %s on bridge %s: it came from a "
                "different message than the card.",
                post.handle,
                self._bridge_id,
            )
            return Refused(
                reason="that control does not belong to this card",
                handle=post.handle,
                card_ref=_card_thread(post),
            )
        if row is None:
            return _gone(post)
        form = posted_form(approval_request(row, None))
        answer: RequestResult | Unanswerable
        if isinstance(pressed, str):
            answer = resolve_pressed_option(form, pressed)
        elif pressed is not None:
            answer = resolve_pressed_position(form, pressed)
        elif voted_on is not None:
            answer = _voted(form, interaction.picked)
        else:
            answer = _picked(form, interaction.picked)
        return await self._answer(interaction, post, answer)

    def _unknown_poll(self, interaction: InboundInteraction, poll_ref: str) -> Refused:
        """A vote on one of the app's polls that names no card: the poll was
        a link prompt, whose token only the process that sent it held, or a
        card no longer kept. Nothing else will take it up, so the voter is
        told it changed nothing rather than left waiting; how to link again
        only in a direct chat, where a link prompt is sent."""
        logger.warning(
            "A vote on poll %s in %s on bridge %s matches no card, and its token "
            "is no longer known (a restart, or another process sent it); "
            "telling the voter nothing changed.",
            poll_ref,
            interaction.channel_id,
            self._bridge_id,
        )
        return Refused(
            reason=_UNKNOWN_POLL_DIRECT
            if self._is_direct_chat(interaction.channel_id)
            else _UNKNOWN_POLL,
            handle=None,
            card_ref=poll_ref,
        )

    async def for_text(self, message: InboundMessage) -> Answered | Refused | None:
        if message.sender_is_app:
            return None
        answer = parse_text_answer(message.content)
        if answer is not None and answer.handle is not None:
            return await self._named(message, answer)
        if message.root_id is None:
            return None
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            post = await self._posts.get_by_post(
                db, self._bridge_id, message.channel_id, message.root_id
            )
            direct = post is not None
            if post is None:
                post = await self._posts.latest_in_thread(
                    db, self._bridge_id, message.channel_id, message.root_id
                )
            if post is None or post.external_post_id is None:
                return None
            row = await self._request_of(db, post)
        if row is None:
            return _gone(post) if answer is not None and direct else None
        request = approval_request(row, None)
        form = posted_form(request)
        if answer is not None and takes_a_bare_decision(form):
            if not direct or not await self._is_first_reply(
                message.channel_id, message.root_id, message.message_ref
            ):
                return None
            return await self._answer(message, post, resolve_text_answer(form, answer))
        if row.state != "open":
            return None
        picked = resolve_plain_reply(request, form, message.content)
        if picked is None or isinstance(picked, Unanswerable):
            return None
        answered = await self._answer(message, post, picked)
        # A reply that read as an option but was refused (the sender may not
        # answer for this agent, or it was answered a moment ago) was chat all
        # along, and is not told off as a failed answer.
        return answered if isinstance(answered, Answered) else None

    async def waiting_notice(self, message: InboundMessage) -> Waiting | None:
        """Once per card, tell someone who could answer it that it is waiting.

        For a message that was not an answer, sent while a card in the channel
        is open: the agent is blocked on that card and reads the message only
        after it is answered, so the person is told how to answer rather than
        left wondering why nothing happened. Only someone who may answer is
        told, and only the first time, so the channel's other talk is left
        alone. Remembered per bridge process: after a restart it may be said
        once more.
        """
        if message.sender_is_app:
            return None
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            post = await self._posts.newest_open_in_channel(
                db, self._bridge_id, message.channel_id
            )
            if post is None:
                return None
            key = (post.agent_id, post.session_id, post.request_id)
            if key in self._noticed:
                return None
            row = await self._request_of(db, post)
        if row is None or row.room_id is None:
            return None
        mxid = await self._identify(message)
        if mxid is None:
            return None
        try:
            await self._service.authorize_room_control(
                post.agent_id, row.room_id, PlatformPerson(mxid), doing="answer it"
            )
        except SessionError:
            return None
        self._noticed.add(key)
        return Waiting(text=_waiting(post.handle), card_ref=_card_thread(post))

    async def _named(
        self, message: InboundMessage, answer: TextAnswer
    ) -> Answered | Refused | None:
        async with tenant_session(self._sessions, require_tenant_id()) as db:
            post = await self._post_for(db, message, answer)
            if post is None:
                return None
            row = await self._request_of(db, post)
        if post.external_post_id is None:
            logger.warning(
                "Refusing a typed answer to unconfirmed card %s on bridge %s.",
                post.handle,
                self._bridge_id,
            )
            return None
        if row is None:
            return _gone(post)
        form = posted_form(approval_request(row, None))
        return await self._answer(message, post, resolve_text_answer(form, answer))

    async def _post_for(
        self, db: AsyncSession, message: InboundMessage, answer: TextAnswer
    ) -> ApprovalRequestPost | None:
        assert answer.handle is not None
        if not answer.handle.upper().startswith(HANDLE_PREFIX):
            return None
        return await self._posts.get_by_handle(
            db, self._bridge_id, message.channel_id, answer.handle
        )

    async def _request_of(
        self, db: AsyncSession, post: ApprovalRequestPost
    ) -> ApprovalRequest | None:
        return await self._approvals.get(
            db, post.agent_id, post.session_id, post.request_id, for_update=False
        )

    async def _answer(
        self,
        actor: InboundActor,
        post: ApprovalRequestPost,
        answer: RequestResult | Unanswerable,
    ) -> Answered | Refused:
        if isinstance(answer, Unanswerable):
            return Refused(
                reason=answer.reason, handle=post.handle, card_ref=_card_thread(post)
            )
        mxid = await self._identify(actor)
        if mxid is None:
            logger.warning(
                "Ignoring an answer to card %s: no Switch identity for %s on bridge %s.",
                post.handle,
                actor.sender_id,
                self._bridge_id,
            )
            return Refused(
                reason=_NO_IDENTITY, handle=post.handle, card_ref=_card_thread(post)
            )
        try:
            await self._service.answer_approval(
                post.agent_id,
                post.session_id,
                post.request_id,
                answer=answer,
                answerer=PlatformPerson(mxid),
            )
        except SessionError as error:
            logger.warning(
                "Answer to card %s on bridge %s refused (%s): %s",
                post.handle,
                self._bridge_id,
                error.code,
                error,
            )
            return Refused(
                reason=_as_reason(str(error)),
                handle=post.handle,
                card_ref=_card_thread(post),
            )
        return Answered(handle=post.handle)


def _card_thread(post: ApprovalRequestPost) -> str | None:
    """The thread a card is in: the root it was posted under, or the card itself
    when it was posted at the top level. A platform threads a reply under a
    root, not under another reply."""
    return post.thread_ref or post.external_post_id


def _waiting(handle: str) -> str:
    """Points at the card rather than saying how to answer it. Only the card
    knows whether it was drawn with buttons, which typed form fits its
    questions and where a reply has to go on this platform, and it says so in
    its own footer; a notice that guesses gets one of them wrong somewhere, and
    one delivered by direct message invites a reply where no answer lands."""
    return (
        f"The agent is waiting for an answer to {handle} and will read your "
        f"message once it is answered. Answer {handle} first; its card shows how."
    )


def _gone(post: ApprovalRequestPost) -> Refused:
    return Refused(
        reason="its request no longer exists",
        handle=post.handle,
        card_ref=_card_thread(post),
    )


def _as_reason(message: str) -> str:
    """A service error as the end of "…did not land, because …"."""
    text = message.strip().rstrip(".")
    return text[:1].lower() + text[1:] if text else "Switch refused it"
