"""One Zulip bot per agent, made and kept in line through the owner account
of the connection (`ZulipConnectionConfig.owner_email`).

Zulip shows every message under the account that sent it, with no way to
post under another name, so an agent's posts carry its own name and picture
only from an account of its own. Zulip lets only people make bots, so the
bots are made with the owner's key, and each bot's key is read back with it
by every process that needs it: no agent's key is stored.

An agent's bot is known by its email, `switch-<agent id>-bot@…`: an agent's
id never changes, so its bot survives a rename on either side, and no
person's bot is taken for one by chance.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentIdentityConflict,
)
from switch_core.bridges.collaboration.zulip.client import Pace, ZulipError
from switch_core.bridges.collaboration.zulip.config import (
    ENDS_LIKE_A_MENTION_ID,
    GENERIC_BOT,
    NAME_LIMIT,
    NAME_REFUSED,
    printable,
)
from switch_core.outbound import OutboundURLRefused

logger = logging.getLogger(__name__)

_AGENT_EMAIL = re.compile(r"^switch-[0-9a-f]{32}-bot@", re.IGNORECASE)
# The highest number an agent's bot is given to tell its name apart from
# another account's that holds it (`numbered`).
_NUMBERED_UP_TO = 50
_NUMBERED = re.compile(r"^.* \((?P<number>[0-9]+)\)$", re.DOTALL)
# How many bots `retire_all` deactivates at once. Zulip takes seconds over
# each, so one at a time keeps a connection with hundreds of agents an hour;
# eight still leaves most of the owner's allowance.
_RETIRING_AT_ONCE = 8
# What Zulip answers a name another account keeps from being given
# (`check_full_name`, `check_bot_name_available`).
_NAME_HELD = (
    "Name is already in use.",
    "Unique names required in this organization.",
    "There is already an active bot named ",
)


class AgentBotElsewhere(AgentIdentityConflict):
    """The agent's bot exists, but not as a bot of the agent bots owner: made
    by a former owner, or an account that took its address. Switch takes over
    no account another person owns, so the agent posts through the Switch
    bot until the bot is given to the owner. `earlier_owner` where it is the
    bot of an owner this connection had before, which an owner who is an
    organization admin is given."""

    def __init__(
        self, message: str, *, owner_name: str | None, earlier_owner: bool
    ) -> None:
        super().__init__(message)
        self.owner_name = owner_name
        self.earlier_owner = earlier_owner


@dataclass
class AgentBot:
    agent_id: str
    agent_name: str
    user_id: int
    email: str
    full_name: str
    client: httpx.AsyncClient


class Roster:
    """The organization's accounts as one `GET /users` gives them, deactivated
    too, indexed by the names Zulip checks a new or changed name against."""

    def __init__(self, members: Sequence[dict[str, Any]]) -> None:
        self.by_email: dict[str, dict[str, Any]] = {}
        self._by_id: dict[int, dict[str, Any]] = {}
        # Bots by their short name, the part of the email before "-bot@".
        self._by_short_name: dict[str, dict[str, Any]] = {}
        # Active accounts by their name as written; every account by its
        # name once folded (`_folded`).
        self._named: dict[str, set[int]] = {}
        self._folded: dict[str, set[int]] = {}
        for member in members:
            self.update(member)

    def of_short_name(self, short: str) -> dict[str, Any] | None:
        return self._by_short_name.get(short.lower())

    def name_of(self, user_id: object) -> str | None:
        member = self._by_id.get(user_id) if isinstance(user_id, int) else None
        return str(member["full_name"]) if member is not None else None

    def holder(
        self, name: str, *, unique: bool, besides: int | None
    ) -> dict[str, Any] | None:
        """The account other than `besides` that keeps `name` from being
        given: an active one named exactly so, and where the organization
        requires unique names, any one whose name folds the same way."""
        held = set(self._named.get(name.strip(), ()))
        if unique:
            held |= self._folded.get(_folded(name), set())
        if besides is not None:
            held.discard(besides)
        return self._by_id[min(held)] if held else None

    def update(self, member: dict[str, Any]) -> None:
        """Take in an account as Zulip has it now: made, renamed or brought
        back."""
        user_id = int(member["user_id"])
        before = self._by_id.get(user_id)
        if before is not None:
            self._named.get(str(before["full_name"]).strip(), set()).discard(user_id)
            self._folded.get(_folded(str(before["full_name"])), set()).discard(user_id)
        self._by_id[user_id] = member
        email = str(member["email"]).lower()
        self.by_email[email] = member
        short, bot, _ = email.partition("-bot@")
        if bot:
            self._by_short_name[short] = member
        name = str(member["full_name"])
        if member.get("is_active", True):
            self._named.setdefault(name.strip(), set()).add(user_id)
        self._folded.setdefault(_folded(name), set()).add(user_id)


def is_agent_bot_email(email: str) -> bool:
    """Whether `email` is the address of an agent's bot, whichever Switch
    made it: told from the address alone, before any bot is known."""
    return _AGENT_EMAIL.match(email) is not None


def short_name(agent_id: str) -> str:
    """The bot's short name, from which Zulip makes its email."""
    hexed = agent_id.replace("-", "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", hexed):
        hexed = hashlib.sha256(agent_id.encode()).hexdigest()[:32]
    return f"switch-{hexed}"


def bot_name(agent: AgentIdentity) -> str:
    """The name the agent's bot shows: its display name, or its name, as far
    as Zulip takes it (`check_full_name`)."""
    for wanted in (agent.display_name or "", agent.name):
        name = "".join(
            character
            for character in wanted
            if character not in NAME_REFUSED and printable(character)
        ).strip()[:NAME_LIMIT]
        while (ending := ENDS_LIKE_A_MENTION_ID.search(name.rstrip())) is not None:
            name = name[: ending.start()]
        name = name.strip()
        if name:
            return name
    return short_name(agent.agent_id)


def numbered(name: str, number: int) -> str:
    """`name` told apart from another account's that holds it, as
    "Name (2)": shortened where the two would be over `NAME_LIMIT`."""
    suffix = f" ({number})"
    return f"{name[: NAME_LIMIT - len(suffix)].rstrip()}{suffix}"


def named_as(full_name: str, agent: AgentIdentity) -> bool:
    """Whether a bot named `full_name` shows the agent's name: as it is
    (`bot_name`), or numbered while another account holds it."""
    name = bot_name(agent)
    if full_name == name:
        return True
    found = _NUMBERED.match(full_name)
    if found is None:
        return False
    number = int(found["number"])
    return 2 <= number <= _NUMBERED_UP_TO and numbered(name, number) == full_name


def _folded(name: str) -> str:
    return unicodedata.normalize("NFKC", name.strip()).casefold()


def _name_held(exc: ZulipError) -> bool:
    return exc.msg.startswith(_NAME_HELD)


class AgentBots:
    """The agents' bots, as the owner account makes and finds them.

    `make_client` gives the client acting as one account, by its email and
    key; `unique_names` whether the organization requires every account's
    name to differ from every other's once folded; `earlier_owners` the
    accounts this connection made bots with before, whose bots an owner who
    is an organization admin takes over. Every call the owner
    makes raises Zulip's refusal as `ZulipError`. One change at a time: two
    would each make the same bot, and Zulip would refuse the second as a
    name in use."""

    def __init__(
        self,
        *,
        owner: httpx.AsyncClient,
        make_client: Callable[[str, str], httpx.AsyncClient],
        unique_names: Callable[[], bool],
        earlier_owners: Callable[[], Collection[int]],
    ) -> None:
        self._owner = owner
        self._make_client = make_client
        self._unique_names = unique_names
        self._earlier_owners = earlier_owners
        self._owner_id: int | None = None
        self._owner_is_admin = False
        self._bots: dict[str, AgentBot] = {}
        self._agent_of_user: dict[int, str] = {}
        # Each bot's key, kept apart from `AgentBot` so no log of one shows it.
        self._keys: dict[str, str] = {}
        # Agents whose bot can't take the name they now have: they post
        # through the Switch bot rather than under the name they had.
        self._misnamed: set[str] = set()
        self._lock = asyncio.Lock()
        self._pace = Pace("the agent bots owner")

    def of_agent(self, agent_name: str) -> AgentBot | None:
        """The bot to post as for the agent, under its name as it is now."""
        return next((bot for bot in self.bots() if bot.agent_name == agent_name), None)

    def of_user(self, user_id: int) -> AgentBot | None:
        """The agent's bot with this user id, under whatever name: a mention
        of it is the agent's, and so is what it posted."""
        agent_id = self._agent_of_user.get(user_id)
        return self._bots.get(agent_id) if agent_id is not None else None

    def known(self) -> list[AgentBot]:
        """Every agent's bot known, under whatever name."""
        return list(self._bots.values())

    def bots(self) -> list[AgentBot]:
        """The bots to post as, each under its agent's name as it is now."""
        return [
            bot
            for agent_id, bot in self._bots.items()
            if agent_id not in self._misnamed
        ]

    async def _roster(self) -> Roster:
        answer = await self._call("GET", "/api/v1/users")
        return Roster(answer.get("members", []))

    @property
    def owner_id(self) -> int | None:
        """The owner account's user id, once Zulip was asked."""
        return self._owner_id

    async def owner_account(self) -> dict[str, Any]:
        """The owner account as Zulip has it now."""
        me = await self._call("GET", "/api/v1/users/me")
        self._owner_id = int(me["user_id"])
        self._owner_is_admin = bool(me.get("is_admin"))
        return me

    async def learn(self, agents: Sequence[AgentIdentity]) -> int:
        """Know the bots the owner made for `agents`, with their keys, making
        and changing none, and let go of those of agents no longer among
        them, and of those the owner no longer has active (deactivated, or
        handed to someone else): `ensure` takes such a bot up again or says
        whose it is. Returns how many of the owner's agent bots belong to
        none of `agents`: they may be another Switch's that shares the
        owner, so they are left as they are."""
        async with self._lock:
            answer = await self._call("GET", "/api/v1/bots")
            owned = {
                str(bot["username"]).lower(): bot
                for bot in answer.get("bots", [])
                if is_agent_bot_email(str(bot["username"]))
            }
            wanted = {short_name(agent.agent_id): agent for agent in agents}
            for agent_id in [
                agent_id
                for agent_id, bot in self._bots.items()
                if short_name(agent_id) not in wanted or bot.email.lower() not in owned
            ]:
                await self._forget(agent_id)
            roster: Roster | None = None
            for email, owned_bot in owned.items():
                agent = wanted.get(email.split("-bot@", 1)[0])
                if agent is None:
                    continue
                key = str(owned_bot["api_key"])
                full_name = str(owned_bot["full_name"])
                known = self._bots.get(agent.agent_id)
                if known is not None and self._keys.get(agent.agent_id) == key:
                    known.agent_name = agent.name
                    known.full_name = full_name
                else:
                    if known is not None:
                        user_id = known.user_id
                    else:
                        if roster is None:
                            roster = await self._roster()
                        user = roster.by_email.get(email)
                        if user is None:
                            continue
                        user_id = int(user["user_id"])
                    await self._remember(
                        agent,
                        user_id=user_id,
                        email=str(owned_bot["username"]),
                        full_name=full_name,
                        api_key=key,
                    )
                # Until it is renamed, by whichever process holds the bridge.
                if not named_as(full_name, agent):
                    self._misnamed.add(agent.agent_id)
                else:
                    self._misnamed.discard(agent.agent_id)
            return sum(1 for email in owned if email.split("-bot@", 1)[0] not in wanted)

    async def ensure(
        self, agent: AgentIdentity, roster: Callable[[], Awaitable[Roster]]
    ) -> AgentBot:
        """The agent's bot, made, brought back or renamed as needed. `roster`
        gives the organization's accounts, asked for only where a bot is made
        or renamed, or is numbered.

        Zulip gives a name to one active account only, so where another
        holds the agent's, its bot is numbered ("Name (2)", `numbered`), and
        given the name as it is once that is free. Every numbered name held
        too raises `AgentIdentityConflict`, and the agent then posts through
        the Switch bot."""
        async with self._lock:
            name = bot_name(agent)
            bot = self._bots.get(agent.agent_id)
            if bot is None:
                bot = await self._take_up(agent, await roster())
            bot.agent_name = agent.name
            if bot.full_name != name:
                found = await roster()
                if not named_as(bot.full_name, agent):
                    # Until it is renamed: never under the name it had.
                    self._misnamed.add(agent.agent_id)
                    await self._rename(
                        agent, bot, self._free_name(agent, found, besides=bot.user_id)
                    )
                elif self._held(name, found, besides=bot.user_id, unique=True) is None:
                    try:
                        await self._rename(agent, bot, name)
                    except AgentIdentityConflict as exc:
                        logger.info(
                            "The Zulip bot of agent %s keeps its numbered name: %s",
                            agent.name,
                            exc,
                        )
                member = found.by_email.get(bot.email.lower())
                if member is not None:
                    found.update({**member, "full_name": bot.full_name})
            self._misnamed.discard(agent.agent_id)
            return bot

    def rosters(self) -> Callable[[], Awaitable[Roster]]:
        """A source of the organization's accounts that asks Zulip once, for
        one round of `ensure`."""
        found: list[Roster] = []

        async def roster() -> Roster:
            if not found:
                found.append(await self._roster())
            return found[0]

        return roster

    async def set_picture(self, bot: AgentBot, image: bytes) -> None:
        await self._call(
            "PATCH",
            f"/api/v1/bots/{bot.user_id}",
            files={"file": ("icon.png", image, "image/png")},
        )

    async def retire(self, agent_id: str) -> None:
        """Deactivate the agent's bot, known or not, where the owner owns it
        now: one a Zulip admin gave to someone else, even after Switch took
        it up, is theirs, and an owner who is an admin could deactivate it
        anyway. Its posts stay, under its name."""
        async with self._lock:
            bot = self._bots.get(agent_id)
            if bot is not None:
                found = await self._call("GET", f"/api/v1/users/{bot.user_id}")
                user: dict[str, Any] | None = found["user"]
            else:
                user = (await self._roster()).of_short_name(short_name(agent_id))
            if await self._retire_user(agent_id, user):
                logger.info("Deactivated the Zulip bot of agent %s", agent_id)

    async def retire_all(self, agent_ids: Collection[str]) -> list[str]:
        """Deactivate the bots of `agent_ids`, each as `retire` does, from one
        look at the organization's accounts, each call paced to Zulip's rate
        limit, since there may be hundreds, and `_RETIRING_AT_ONCE` at a time:
        the ids of the agents whose bot Zulip wouldn't deactivate, each said
        in the log."""
        async with self._lock:
            roster = await self._roster()
            if self._owner_id is None:
                await self.owner_account()
            gate = asyncio.Semaphore(_RETIRING_AT_ONCE)
            left: list[str] = []

            async def retire(agent_id: str) -> bool:
                async with gate:
                    user = roster.of_short_name(short_name(agent_id))
                    try:
                        return await self._retire_user(agent_id, user)
                    except (ZulipError, httpx.HTTPError, OutboundURLRefused) as exc:
                        logger.warning(
                            "Could not deactivate the Zulip bot of agent %s: %s",
                            agent_id,
                            exc,
                        )
                        left.append(agent_id)
                        return False

            retired = await asyncio.gather(
                *(retire(agent_id) for agent_id in sorted(agent_ids))
            )
            deactivated = sum(retired)
            left.sort()
            logger.info(
                "Deactivated the Zulip bots of %d of %d agents",
                deactivated,
                len(agent_ids),
            )
            return left

    async def forget(self, agent_id: str) -> None:
        """Stop posting as the agent's bot, changing nothing in Zulip: it no
        longer acts, so it is looked for again at the next sync."""
        async with self._lock:
            await self._forget(agent_id)

    async def forget_all(self) -> None:
        """Stop posting as every agent's bot, changing nothing in Zulip."""
        async with self._lock:
            for agent_id in list(self._bots):
                await self._forget(agent_id)

    async def close(self) -> None:
        for bot in self._bots.values():
            await bot.client.aclose()
        self._bots.clear()
        self._agent_of_user.clear()
        self._keys.clear()
        await self._owner.aclose()

    async def _retire_user(self, agent_id: str, user: dict[str, Any] | None) -> bool:
        """Deactivate the account `user`, as Zulip has it now, as the agent's
        bot, where it is active and the owner's; True where it was."""
        if user is None or not user.get("is_active", True):
            await self._forget(agent_id)
            return False
        if self._owner_id is None:
            await self.owner_account()
        if not user.get("is_bot") or user.get("bot_owner_id") != self._owner_id:
            logger.warning(
                "The Zulip bot of agent %s (user %s) isn't the agent bots "
                "owner's, so Switch leaves it active",
                agent_id,
                user["user_id"],
            )
            await self._forget(agent_id)
            return False
        await self._call("DELETE", f"/api/v1/bots/{int(user['user_id'])}")
        await self._forget(agent_id)
        return True

    async def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """One call by the owner account, paced to Zulip's rate limit."""
        return await self._pace.call(self._owner, method, path, **kwargs)

    async def _forget(self, agent_id: str) -> None:
        bot = self._bots.pop(agent_id, None)
        self._keys.pop(agent_id, None)
        self._misnamed.discard(agent_id)
        if bot is not None:
            self._agent_of_user.pop(bot.user_id, None)
            await bot.client.aclose()

    async def _take_up(self, agent: AgentIdentity, roster: Roster) -> AgentBot:
        """The agent's bot, as it is: made where it has none, brought back
        where it was deactivated. One the owner doesn't own is
        `AgentBotElsewhere`."""
        short = short_name(agent.agent_id)
        user = roster.of_short_name(short)
        if user is None:
            name = self._free_name(agent, roster, besides=None)
            made = await self._naming(
                agent,
                name,
                self._call(
                    "POST",
                    "/api/v1/bots",
                    data={
                        "full_name": name,
                        "short_name": short,
                        "bot_type": str(GENERIC_BOT),
                    },
                ),
            )
            user_id = int(made["user_id"])
            found = await self._call("GET", f"/api/v1/users/{user_id}")
            roster.update(found["user"])
            logger.info("Made Zulip bot %s for agent %s", name, agent.name)
            return await self._remember(
                agent,
                user_id=user_id,
                email=str(found["user"]["email"]),
                full_name=name,
                api_key=str(made["api_key"]),
            )
        user_id = int(user["user_id"])
        await self._check_owned(agent, user, roster)
        user = roster.by_email.get(str(user["email"]).lower(), user)
        full_name = str(user["full_name"])
        if not user.get("is_active", True):
            if self._held(full_name, roster, besides=user_id, unique=False):
                # Zulip brings a bot back only under a name no active account
                # holds, and renames one that is deactivated.
                full_name = self._free_name(agent, roster, besides=user_id)
                await self._naming(
                    agent,
                    full_name,
                    self._call(
                        "PATCH",
                        f"/api/v1/bots/{user_id}",
                        data={"full_name": full_name},
                    ),
                )
            await self._naming(
                agent,
                full_name,
                self._call("POST", f"/api/v1/users/{user_id}/reactivate"),
            )
            roster.update({**user, "full_name": full_name, "is_active": True})
            logger.info("Brought back Zulip bot %s for agent %s", full_name, agent.name)
        key = await self._call("GET", f"/api/v1/bots/{user_id}/api_key")
        return await self._remember(
            agent,
            user_id=user_id,
            email=str(user["email"]),
            full_name=full_name,
            api_key=str(key["api_key"]),
        )

    async def _check_owned(
        self, agent: AgentIdentity, user: dict[str, Any], roster: Roster
    ) -> None:
        if self._owner_id is None:
            await self.owner_account()
        if user.get("is_bot") and user.get("bot_owner_id") == self._owner_id:
            return
        earlier = (
            bool(user.get("is_bot"))
            and user.get("bot_owner_id") in self._earlier_owners()
        )
        if earlier and self._owner_is_admin:
            await self._call(
                "PATCH",
                f"/api/v1/bots/{user['user_id']}",
                data={"bot_owner_id": str(self._owner_id)},
            )
            roster.update({**user, "bot_owner_id": self._owner_id})
            logger.info(
                "Gave the Zulip bot of agent %s, made by an earlier agent bots "
                "owner, to the owner set now",
                agent.name,
            )
            return
        owner = roster.name_of(user.get("bot_owner_id")) if user.get("is_bot") else None
        held_by = f"a bot {owner} owns" if owner else "an account Switch didn't make"
        remedy = (
            "Set an organization admin as the agent bots owner and Switch moves "
            "the bot over, or a Zulip admin can give it to the owner "
            "(Organization settings, then Bots)."
            if earlier
            else "A Zulip admin can give the bot to the owner (Organization "
            "settings, then Bots), or set its owner as the agent bots owner again."
        )
        raise AgentBotElsewhere(
            f"The Zulip address of agent {agent.name}'s bot ({user['email']}) "
            f"belongs to {held_by}, not to the agent bots owner set on this "
            f"connection, so the agent posts through the Switch bot. {remedy}",
            owner_name=owner,
            earlier_owner=earlier,
        )

    def _held(
        self, name: str, roster: Roster, *, besides: int | None, unique: bool
    ) -> dict[str, Any] | None:
        """The account other than `besides` that keeps `name` from being
        given, as Zulip checks: another active account named so exactly, or
        where it requires unique names and `unique` says the change is checked
        for them (not a reactivation), any account once folded."""
        return roster.holder(
            name, unique=unique and self._unique_names(), besides=besides
        )

    def _free_name(
        self, agent: AgentIdentity, roster: Roster, *, besides: int | None
    ) -> str:
        """The name the agent's bot is to take: the agent's (`bot_name`), or
        where another account holds it, the lowest numbered one free."""
        name = bot_name(agent)
        for candidate in (
            name,
            *(numbered(name, number) for number in range(2, _NUMBERED_UP_TO + 1)),
        ):
            if self._held(candidate, roster, besides=besides, unique=True) is None:
                return candidate
        raise AgentIdentityConflict(
            f"Zulip already has accounts named {name!r} and every numbered "
            f"name up to {numbered(name, _NUMBERED_UP_TO)!r}, so agent "
            f"{agent.name} posts through the Switch bot. Rename the agent."
        )

    async def _rename(self, agent: AgentIdentity, bot: AgentBot, name: str) -> None:
        await self._naming(
            agent,
            name,
            self._call(
                "PATCH", f"/api/v1/bots/{bot.user_id}", data={"full_name": name}
            ),
        )
        logger.info("Renamed the Zulip bot of agent %s to %s", agent.name, name)
        bot.full_name = name

    async def _naming[T](
        self, agent: AgentIdentity, name: str, change: Awaitable[T]
    ) -> T:
        """`change` to the bot's name, Zulip's refusal of a name another
        account holds raised as `AgentIdentityConflict`."""
        try:
            return await change
        except ZulipError as exc:
            if not _name_held(exc):
                raise
            raise self._conflict(agent, name) from exc

    def _conflict(self, agent: AgentIdentity, name: str) -> AgentIdentityConflict:
        return AgentIdentityConflict(
            f"Zulip keeps the name {name!r} for another account, so agent "
            f"{agent.name} posts through the Switch bot until the next sync "
            "names its bot again."
        )

    async def _remember(
        self,
        agent: AgentIdentity,
        *,
        user_id: int,
        email: str,
        full_name: str,
        api_key: str,
    ) -> AgentBot:
        await self._forget(agent.agent_id)
        bot = AgentBot(
            agent_id=agent.agent_id,
            agent_name=agent.name,
            user_id=user_id,
            email=email,
            full_name=full_name,
            client=self._make_client(email, api_key),
        )
        self._bots[agent.agent_id] = bot
        self._agent_of_user[user_id] = agent.agent_id
        self._keys[agent.agent_id] = api_key
        return bot
