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
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentIdentityConflict,
)
from switch_core.bridges.collaboration.zulip.client import call
from switch_core.bridges.collaboration.zulip.config import GENERIC_BOT

logger = logging.getLogger(__name__)

# What Zulip refuses in a name (`UserProfile.NAME_INVALID_CHARS`), and its
# longest.
_NAME_REFUSED = frozenset('*`\\>"@')
_NAME_LIMIT = 100
_ENDS_LIKE_A_MENTION_ID = re.compile(r"\|\d+$")
_AGENT_EMAIL = re.compile(r"^switch-[0-9a-f]{32}-bot@", re.IGNORECASE)


@dataclass
class AgentBot:
    agent_id: str
    agent_name: str
    user_id: int
    email: str
    full_name: str
    client: httpx.AsyncClient


@dataclass(frozen=True)
class Roster:
    """The organization's accounts as one `GET /users` gives them: the names
    (`_folded`) its active accounts hold, which no new bot may take, and
    every account, deactivated too, by email."""

    taken: set[str]
    by_email: dict[str, dict[str, Any]]

    def of_short_name(self, short: str) -> dict[str, Any] | None:
        prefix = f"{short}-bot@"
        return next(
            (user for email, user in self.by_email.items() if email.startswith(prefix)),
            None,
        )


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
    as Zulip takes it."""
    for wanted in (agent.display_name or "", agent.name):
        name = "".join(
            character
            for character in wanted
            if character not in _NAME_REFUSED and character.isprintable()
        ).strip()
        name = _ENDS_LIKE_A_MENTION_ID.sub("", name)[:_NAME_LIMIT].strip()
        if name:
            return name
    return short_name(agent.agent_id)


def _folded(name: str) -> str:
    return unicodedata.normalize("NFKC", name.strip()).casefold()


class AgentBots:
    """The agents' bots, as the owner account makes and finds them.

    `make_client` gives the client acting as one account, by its email and
    key. Every call the owner makes raises Zulip's refusal as `ZulipError`.
    One change at a time: two would each make the same bot, and Zulip would
    refuse the second as a name in use."""

    def __init__(
        self,
        *,
        owner: httpx.AsyncClient,
        make_client: Callable[[str, str], httpx.AsyncClient],
    ) -> None:
        self._owner = owner
        self._make_client = make_client
        self._bots: dict[str, AgentBot] = {}
        self._agent_of_user: dict[int, str] = {}
        # Each bot's key, kept apart from `AgentBot` so no log of one shows it.
        self._keys: dict[str, str] = {}
        # Agents whose bot can't take the name they now have: they post
        # through the Switch bot rather than under the name they had.
        self._misnamed: set[str] = set()
        self._lock = asyncio.Lock()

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
        answer = await call(self._owner, "GET", "/api/v1/users")
        members = answer.get("members", [])
        return Roster(
            taken={
                _folded(str(member["full_name"]))
                for member in members
                if member.get("is_active", True)
            },
            by_email={str(member["email"]).lower(): member for member in members},
        )

    async def learn(self, agents: Sequence[AgentIdentity]) -> int:
        """Know the bots the owner made for `agents`, with their keys, making
        and changing none, and let go of those of agents no longer among
        them. Returns how many of the owner's agent bots belong to none of
        `agents`: they may be another Switch's that shares the owner, so
        they are left as they are."""
        async with self._lock:
            answer = await call(self._owner, "GET", "/api/v1/bots")
            owned = {
                str(bot["username"]).lower(): bot
                for bot in answer.get("bots", [])
                if is_agent_bot_email(str(bot["username"]))
            }
            wanted = {short_name(agent.agent_id): agent for agent in agents}
            for agent_id in [
                agent_id
                for agent_id in self._bots
                if short_name(agent_id) not in wanted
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
                if full_name != bot_name(agent):
                    self._misnamed.add(agent.agent_id)
                else:
                    self._misnamed.discard(agent.agent_id)
            return sum(1 for email in owned if email.split("-bot@", 1)[0] not in wanted)

    async def ensure(
        self, agent: AgentIdentity, roster: Callable[[], Awaitable[Roster]]
    ) -> AgentBot:
        """The agent's bot, made, brought back or renamed as needed. `roster`
        gives the organization's accounts, asked for only where a bot is made
        or renamed.

        A name an active account other than this agent's bot holds raises
        `AgentIdentityConflict`: Zulip gives a name to one active account
        only, and the agent then posts through the Switch bot."""
        async with self._lock:
            name = bot_name(agent)
            bot = self._bots.get(agent.agent_id)
            if bot is None:
                bot = await self._take_up(agent, name, await roster())
            bot.agent_name = agent.name
            if bot.full_name != name:
                found = await roster()
                try:
                    self._check_free(agent, name, found, own=bot.full_name)
                except AgentIdentityConflict:
                    self._misnamed.add(agent.agent_id)
                    raise
                await call(
                    self._owner,
                    "PATCH",
                    f"/api/v1/bots/{bot.user_id}",
                    data={"full_name": name},
                )
                found.taken.discard(_folded(bot.full_name))
                found.taken.add(_folded(name))
                logger.info("Renamed the Zulip bot of agent %s to %s", agent.name, name)
                bot.full_name = name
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
        await call(
            self._owner,
            "PATCH",
            f"/api/v1/bots/{bot.user_id}",
            files={"file": ("icon.png", image, "image/png")},
        )

    async def retire(self, agent_id: str) -> None:
        """Deactivate the agent's bot, known or not. Its posts stay, under its
        name."""
        async with self._lock:
            bot = self._bots.get(agent_id)
            if bot is not None:
                user_id = bot.user_id
            else:
                user = (await self._roster()).of_short_name(short_name(agent_id))
                if user is None or not user.get("is_active", True):
                    return
                user_id = int(user["user_id"])
            await call(self._owner, "DELETE", f"/api/v1/bots/{user_id}")
            logger.info("Deactivated the Zulip bot of agent %s", agent_id)
            await self._forget(agent_id)

    async def forget(self, agent_id: str) -> None:
        """Stop posting as the agent's bot, changing nothing in Zulip: it no
        longer acts, so it is looked for again at the next sync."""
        async with self._lock:
            await self._forget(agent_id)

    async def close(self) -> None:
        for bot in self._bots.values():
            await bot.client.aclose()
        self._bots.clear()
        self._agent_of_user.clear()
        self._keys.clear()
        await self._owner.aclose()

    async def _forget(self, agent_id: str) -> None:
        bot = self._bots.pop(agent_id, None)
        self._keys.pop(agent_id, None)
        self._misnamed.discard(agent_id)
        if bot is not None:
            self._agent_of_user.pop(bot.user_id, None)
            await bot.client.aclose()

    async def _take_up(
        self, agent: AgentIdentity, name: str, roster: Roster
    ) -> AgentBot:
        """The agent's bot, as it is: made where it has none, brought back
        where it was deactivated."""
        short = short_name(agent.agent_id)
        user = roster.of_short_name(short)
        if user is None:
            self._check_free(agent, name, roster, own=None)
            made = await call(
                self._owner,
                "POST",
                "/api/v1/bots",
                data={
                    "full_name": name,
                    "short_name": short,
                    "bot_type": str(GENERIC_BOT),
                },
            )
            user_id = int(made["user_id"])
            found = await call(self._owner, "GET", f"/api/v1/users/{user_id}")
            roster.taken.add(_folded(name))
            logger.info("Made Zulip bot %s for agent %s", name, agent.name)
            return await self._remember(
                agent,
                user_id=user_id,
                email=str(found["user"]["email"]),
                full_name=name,
                api_key=str(made["api_key"]),
            )
        user_id = int(user["user_id"])
        full_name = str(user["full_name"])
        if not user.get("is_active", True):
            self._check_free(agent, full_name, roster, own=None)
            await call(self._owner, "POST", f"/api/v1/users/{user_id}/reactivate")
            roster.taken.add(_folded(full_name))
            logger.info("Brought back Zulip bot %s for agent %s", full_name, agent.name)
        key = await call(self._owner, "GET", f"/api/v1/bots/{user_id}/api_key")
        return await self._remember(
            agent,
            user_id=user_id,
            email=str(user["email"]),
            full_name=full_name,
            api_key=str(key["api_key"]),
        )

    def _check_free(
        self, agent: AgentIdentity, name: str, roster: Roster, *, own: str | None
    ) -> None:
        if _folded(name) in roster.taken and (
            own is None or _folded(own) != _folded(name)
        ):
            raise AgentIdentityConflict(
                f"Zulip already has an account named {name!r}, so agent "
                f"{agent.name} posts through the Switch bot. Rename the agent "
                "or that account."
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
