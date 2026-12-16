"""What a run's cleanup finds and what counts as left behind. A fake gateway;
no server."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))

from seed import Admin, RequestIds, rows_left_behind, teardown  # noqa: E402

RUN = "20261215t010000"
NAME = f"load-{RUN}-"


class Gateway:
    """The lists a cleanup reads and the deletes it sends. `/agents` answers
    a page at a time, as the server does: `page` rows and an `X-Next-Cursor`
    while more follow."""

    def __init__(self, agents: int, page: int) -> None:
        self.agents = [{"id": f"a{n}", "name": f"{NAME}{n:05d}"} for n in range(agents)]
        self.page = page
        self.listings = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/gateway")
        if request.method == "GET" and path == "/agents":
            self.listings += 1
            start = int(request.url.params.get("cursor", "0"))
            rows = self.agents[start : start + self.page]
            more = start + self.page < len(self.agents)
            headers = {"X-Next-Cursor": str(start + self.page)} if more else {}
            return httpx.Response(200, json=rows, headers=headers)
        if request.method == "DELETE" and path.startswith("/agents/"):
            gone = path.rsplit("/", 1)[1]
            self.agents = [a for a in self.agents if a["id"] != gone]
            return httpx.Response(200, json={"ok": True})
        if request.method == "GET" and path in ("/rooms", "/api-keys"):
            return httpx.Response(200, json=[])
        # Agent management is off on this server: no managed agents, no controllers.
        return httpx.Response(404)


def _admin(gateway: Gateway) -> Admin:
    admin = Admin("https://gateway.test", RequestIds("t"))
    admin.http = httpx.AsyncClient(
        base_url="https://gateway.test", transport=httpx.MockTransport(gateway)
    )
    admin._cookie = "cookie-load"
    return admin


def test_the_cleanup_deletes_agents_past_the_lists_first_page() -> None:
    gateway = Gateway(agents=25, page=10)

    done = asyncio.run(teardown(_admin(gateway), RUN, log=lambda _line: None))

    # All 25, not the 10 the first page held, and the count of what is left
    # reads every page too.
    assert done["agents_deleted"] == 25
    assert done["left_agents"] == 0
    assert gateway.agents == []


def test_what_the_lists_cannot_see_is_still_reported_as_left() -> None:
    gateway = Gateway(agents=25, page=10)
    admin = _admin(gateway)

    async def one_page_only() -> dict[str, int]:
        # A server that stops answering deletes part way: 15 stay.
        gateway.agents = gateway.agents[:15]
        refuse = gateway.__call__

        def no_deletes(request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE":
                return httpx.Response(500, text="database is down")
            return refuse(request)

        admin.http = httpx.AsyncClient(
            base_url="https://gateway.test", transport=httpx.MockTransport(no_deletes)
        )
        return await teardown(admin, RUN, log=lambda _line: None)

    done = asyncio.run(one_page_only())

    assert done["agents_deleted"] == 0
    assert done["errors"] == 15
    # Past the first page of 10: the count follows the cursor.
    assert done["left_agents"] == 15


def test_a_clean_database_leaves_nothing_to_say() -> None:
    clean = {
        "agents": 0,
        "agent_clients_without_an_agent": 0,
        "api_keys": 0,
        "rooms_active": 0,
        # Where a run's rooms end: never a leftover.
        "rooms_archived": 1200,
    }
    assert rows_left_behind(clean) == []


def test_rows_the_lists_did_not_show_are_named_with_their_counts() -> None:
    rows = {
        "agents": 0,
        "agent_clients_without_an_agent": 31_000,
        "api_keys": 4,
        "rooms_active": 0,
        "rooms_archived": 9,
    }
    assert rows_left_behind(rows) == [
        "31000 agent_clients_without_an_agent",
        "4 api_keys",
    ]
