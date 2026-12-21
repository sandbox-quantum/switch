"""What a run's cleanup finds and what counts as left behind. A fake gateway;
no server."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from kube import Refused, guard_cleanup  # noqa: E402
from seed import (  # noqa: E402
    Admin,
    RequestIds,
    made_by,
    rows_left_behind,
    run_that_made,
    teardown,
)

RUN = "20261215t010000"
NAME = f"load-{RUN}-"


class Gateway:
    """The lists a cleanup reads and the deletes it sends. `/agents` answers
    a page at a time, as the server does: `page` rows and an `X-Next-Cursor`
    while more follow."""

    def __init__(self, agents: int, page: int) -> None:
        self.agents = [
            {
                "id": f"a{n}",
                "name": f"{NAME}{n:05d}",
                "description": f"load test {RUN}, removed when the run ends",
            }
            for n in range(agents)
        ]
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


def test_a_row_is_a_runs_only_when_its_name_and_its_description_both_say_so() -> None:
    ours = {
        "name": f"{NAME}a0001",
        "description": f"load test {RUN}, removed when the run ends",
    }
    assert run_that_made(ours) == RUN
    assert made_by(ours, RUN) and made_by(ours, "*")
    assert not made_by(ours, "20261214t010000")
    # A room is described with the run alone, with no comma after it.
    assert (
        run_that_made({"name": f"{NAME}r0001", "description": f"load test {RUN}"})
        == RUN
    )

    for not_ours in (
        # Someone's own agent whose name happens to start the same way.
        {"name": "load-balancer", "description": "Balances the incoming load"},
        # Named like the run's, described by a person.
        {"name": f"{NAME}a0002", "description": "my agent"},
        # Described like a run's, under a name of another run.
        {"name": "load-other-a0001", "description": f"load test {RUN}"},
        {"name": f"{NAME}a0003", "description": None},
        {"name": f"{NAME}a0004"},
    ):
        assert run_that_made(not_ours) is None
        assert not made_by(not_ours, "*")


def test_a_cleanup_of_every_run_leaves_an_agent_that_is_only_named_like_one() -> None:
    gateway = Gateway(agents=3, page=10)
    gateway.agents.append(
        {"id": "theirs", "name": "load-balancer", "description": "Balances the load"}
    )

    done = asyncio.run(teardown(_admin(gateway), "*", log=lambda _line: None))

    assert done["agents_deleted"] == 3
    assert [a["id"] for a in gateway.agents] == ["theirs"]
    assert done["left_agents"] == 0
    assert done["unmarked"] == 1


def test_the_cleanup_command_runs_only_in_the_load_tests_own_namespace() -> None:
    guard_cleanup("switch-staging")
    for elsewhere in (
        "switch",
        "switch-dev",
        "switch-dev-abel",
        "switch-prod",
        "default",
    ):
        with pytest.raises(Refused, match="runs only in switch-staging"):
            guard_cleanup(elsewhere)
